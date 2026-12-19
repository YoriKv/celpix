"""The tile canvas: draws the rendered image at integer zoom, optional grid
(two levels at a selectable :class:`~celpix.core.document.GridMode` scale, in a
selectable :class:`GridStyle` — see :meth:`Canvas._draw_grid`).

A fixed-size widget the main window drops into a scroll area. It owns no model;
it is handed a ready :class:`QImage` by the render bridge and only scales/paints
it, plus the overlays a gesture needs (marquee, float, pen preview, rearrange
drop target). Selection is expressed in **window slot indices**
(0 .. visible tiles - 1): the canvas reports the pressed and dragged-to slots and
paints whatever *set* of slots it is told to highlight, while the main window owns
which absolute tiles are selected and what shape the two gesture slots describe —
a linear run of slots or a rectangle of cells (`Selection Shape`). Keeping the
canvas shape-agnostic is why the highlight is a slot set rather than a span: a
rectangle of cells is not a contiguous slot run.

In **pixel mode** (:meth:`Canvas.set_edit_mode`) the same widget becomes a paint
surface: the mouse reports **image-pixel** coordinates through the ``pixel_*``
signals instead of tile slots, and it paints two controller-driven overlays — a
floating selection and a pixel-space marquee. It still owns no model; what a
gesture *does* is the pixel-edit controller's job on the window side.

The **rearrange tool** (:meth:`Canvas.set_rearranging`) is armed over tile mode and
never together with pixel mode, but it is still a modal flag the mouse handlers
check ahead of the mode split, joining the pan and the eyedropper. While armed a
left drag reports slots through the ``rearrange_*`` signals, and the canvas paints
the dragged tile floating under the cursor over an outlined drop target — whether
that drop is *allowed* is the controller's call, since it depends on the
rearrangement.
The **right** drag takes over tile selection there: picking the block to carry is
what the left button would otherwise be for, and the tool has no context menu to
displace.

The **stamp tool** (:meth:`Canvas.set_stamping`) sits beside it, the same modal
flag checked ahead of the same split, and is a tilemap's tool as the rearrange
one is a pixel document's. It claims **both** buttons through the ``stamp_*``
signals — left lays the held tiles into the cell under the cursor and keeps
laying them through a drag; right picks what is already there, a click taking
one cell and a drag taking a rectangle of them — so unlike the rearrange tool it
leaves no button for selection. What a stamp changes is the picture itself and
the controller re-renders it, but two overlays are the tool's own: the held
tiles previewed over the hovered cell (:meth:`Canvas.set_stamp_preview`, the pen
preview's idiom at cell scale), and the outline of a right drag while the
rectangle is being chosen.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator, Sequence
from enum import Enum

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QPainter,
    QPen,
    QPixmap,
    QRegion,
)
from PySide6.QtWidgets import QWidget

from celpix.core.arrangement import BlockLayout
from celpix.core.document import GridMode
from celpix.ui.panzoom import (
    ZOOM_LEVELS,
    PanZoomSurface,
)
from celpix.ui.theme import GRID_FINE_COLOR, GRID_STRUCTURE_COLOR
from celpix.ui.tools import EditMode
from celpix.ui.widgets import paint_selection_outline

# The neutral surround/backing behind the rendered pixels: a fixed mid-gray (not a
# theme color) so it never biases how the art's colors read. The scroll viewport
# paints it around the canvas; the canvas itself paints it over any past-end tiles
# in a partial last row, so the two meet seamlessly.
CANVAS_BACKGROUND = QColor(0x80, 0x80, 0x80)

# What shows through a clear pixel (Transparent 0, or alpha in a direct-color
# view): a checkerboard laid under the image only, never under past-end slots, so
# "see-through" and "nothing here" stay two different looks. Two light grays,
# both off CANVAS_BACKGROUND so a clear pixel never reads as the surround. The
# square is in the *picture's* pixels — half an 8x8 tile — so it scales with the
# zoom and lines up with the tile grid instead of drifting across it.
CLEAR_LIGHT = QColor(0xB0, 0xB0, 0xB0)
CLEAR_DARK = QColor(0x98, 0x98, 0x98)
CLEAR_SQUARE = 4
_clear_brush: QBrush | None = None


def clear_brush() -> QBrush:
    """The checkerboard a clear pixel shows, built on first use: a texture
    needs the graphics stack up, so it cannot be built at import."""
    global _clear_brush
    if _clear_brush is None:
        side = CLEAR_SQUARE * 2
        texture = QImage(side, side, QImage.Format.Format_RGB32)
        texture.fill(CLEAR_LIGHT)
        painter = QPainter(texture)
        painter.fillRect(CLEAR_SQUARE, 0, CLEAR_SQUARE, CLEAR_SQUARE, CLEAR_DARK)
        painter.fillRect(0, CLEAR_SQUARE, CLEAR_SQUARE, CLEAR_SQUARE, CLEAR_DARK)
        painter.end()
        _clear_brush = QBrush(texture)
    return _clear_brush


class GridStyle(Enum):
    """How the grid is drawn — the four conventional line styles. ``value`` is
    the stable
    string persisted in app settings.

    Orthogonal to :class:`~celpix.core.document.GridMode`, which says what the
    lattice *counts*: the style is one app-wide look, the mode is the project's.
    """

    NONE = "none"
    POINT = "point"  # a dot at every tile corner, no lines
    DOT = "dot"  # dotted lines
    DASH = "dash"  # dashed lines
    LINE = "line"  # solid lines


# The lattice's two colors are the theme's constants (:mod:`celpix.ui.theme`),
# re-exported here beside the rest of the grid's settings.
# The opacity a level is drawn at once it is fully faded in, and the stronger one
# the coarse step gets so the two levels stay distinct where both are solid.
GRID_ALPHA = 160
GRID_COARSE_ALPHA = 255
# Below this alpha a level is not worth drawing at all — it would be a smudge on
# the art rather than a lattice. This is what retires a level, in place of a hard
# zoom cutoff: a level *fades* out as its cells shrink and simply stops.
GRID_MIN_ALPHA = 8
# Below this many logical pixels a cell has no room for a digit, and a number
# spilling across its neighbours would say less than nothing.
_ROW_LABEL_MIN = 12
# Auto-opacity. A level whose cells are smaller than this many logical pixels is
# drawn proportionally fainter, so a dense lattice tints the art instead of
# burying it and thins away smoothly as the view zooms out — no popping.
GRID_FADE_PX = 32
# The pixel level has no cell size to measure (its cell *is* the zoom), so it
# fades on the zoom directly: invisible at 2x, full at this zoom and beyond.
GRID_PIXEL_FULL_ZOOM = 16
# The tile grid's coarse step, in tiles — the conventional 8×8, and what
# Workspace.block_grid replaces with the arrangement's own block size.
GRID_COARSE_TILES = 8

# Outline around the one-pixel paint preview. Translucent white reads against the
# art without hiding the previewed colour, and matches the grid's idiom of tinting
# rather than overwriting.
PREVIEW_OUTLINE_COLOR = QColor(0xFF, 0xFF, 0xFF, 0xC0)


def _preview_outline(painter: QPainter, rect: QRect, width: int = 1) -> None:
    """The thin contrasting ring round a preview of what a press would write.

    A preview can be indistinguishable from what is already there — the pen's
    colour on a pixel of that colour, a stamp over the same tiles — so the ring
    is what keeps the target visible either way. ``rect.adjusted``: a 1px pen
    straddles the path, so it is inset to stay inside. ``width`` rings deep, for
    a painter drawing in physical pixels on a scaled screen.
    """
    painter.setPen(QPen(PREVIEW_OUTLINE_COLOR, 1))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for step in range(width):
        painter.drawRect(rect.adjusted(step, step, -1 - step, -1 - step))


# Where a rearrange drag would land. Opaque and thicker than the grid, because
# this marks a destination rather than tinting the art: it has to be findable
# under the floating tile and over any colors. Red is the refusal (a drop that
# would overlap its own source), the one thing the canvas says no to.
DROP_TARGET_COLOR = QColor(0x40, 0xC0, 0xFF)
DROP_REFUSED_COLOR = QColor(0xFF, 0x50, 0x50)
DROP_TARGET_WIDTH = 2


def _paint_band(painter: QPainter, rect: QRect, width: int) -> None:
    """A ``width``-pixel band just inside ``rect``, in the painter's pen.

    One-pixel rings stacked inward rather than one wide pen: a wide aliased pen
    straddles its path by a rounding that differs between odd and even widths,
    and the band has to stay inside the box it marks.
    """
    for step in range(width):
        painter.drawRect(rect.adjusted(step, step, -1 - step, -1 - step))


# Where a fontmap's line ends (:meth:`Canvas.set_line_ends`). Amber for the same
# reason the structural grid is blue: it has to be separable at a glance from
# both levels of the lattice and from the art, and on a fontmap the coarse level
# is already a blue line at every cell boundary — a marker in that colour would
# be a lattice line among lattice lines. Opaque and solid, because unlike the
# grid this is *content*: it says where a string breaks, which nothing else on
# the picture does.
LINE_END_COLOR = QColor(0xFF, 0xA5, 0x28)
LINE_END_WIDTH = 2
# Below this many logical pixels across, a cell has no room for a bar that is not
# most of it. The marker thins to a hairline rather than disappearing: the line
# structure is still the thing being read at that size.
LINE_END_MIN_CELL = 8

# The cell-attribute badges (:meth:`Canvas.set_cell_attrs`): a filled corner
# square on a cell whose priority is set, a hollow one on a cell carrying
# uninterpreted flags. Two invisible fields, so the badge is the only account
# the picture gives of either. Magenta because the annotation colours around it
# are spoken for — amber is the line-end bar, blue both grid levels — and each
# badge is framed in near-black so it stays separable from art of any colour.
ATTR_PRIORITY_COLOR = QColor(0xE8, 0x40, 0xC0)
ATTR_FLAGS_COLOR = QColor(0x40, 0xC0, 0xFF)
ATTR_BADGE_FRAME = QColor(0x20, 0x20, 0x20)
# Bits of one slot's entry in the set_cell_attrs list.
ATTR_PRIORITY_BIT = 1
ATTR_FLAGS_BIT = 2
# Below this many logical pixels across a cell, a badge would be most of the
# tile it annotates; the overlay skips whole rather than shrinking to noise —
# Show Tile IDs' fits-or-skip rule.
ATTR_BADGE_MIN_CELL = 12


def _tile_id_text(value: int) -> str:
    """A cell's tile number as the tilemap controls spell one: ``$1c4``.

    One definition because the overlay measures the widest label before drawing
    any, and a fit tested against a different spelling than the one drawn would
    either clip or hide labels that fit.
    """
    return f"${value:x}"


def _tinted(color: QColor, alpha: int) -> QColor:
    """``color`` at ``alpha``, clamped to a drawable opacity."""
    tinted = QColor(color)
    tinted.setAlpha(max(0, min(255, alpha)))
    return tinted


# Line styles per drawing style; POINT/NONE are handled separately.
_GRID_PEN_STYLES = {
    GridStyle.DOT: Qt.PenStyle.DotLine,
    GridStyle.DASH: Qt.PenStyle.DashLine,
    GridStyle.LINE: Qt.PenStyle.SolidLine,
}

# The grid is periodic, so it is painted as a repeating pixmap rather than line by
# line. That is not a micro-optimisation: Qt's raster engine strokes a *translucent*
# one-pixel line at roughly two hundred times the cost per pixel of blitting one, so
# a full repaint of a large window at high zoom would spend longer on the lattice
# than on the art. Blitting a prepared cell composites identically — source-over is
# associative, so blending the crossings into the cell first and the cell onto the
# canvas after lands on the same colours.
#
# The cell spans one coarse block, which is the mapping's true period. Past this
# many pixels a side it is not worth holding, and a cell that large means so few
# lines that stroking them is cheap anyway — which is what the line path below is
# for. The two go together: a cell only exceeds the cap at a high zoom or on a
# big block, and both of those are exactly when the lines are far enough apart to
# be sparse in the viewport the stroking is clipped to. The dense lattice the
# cache exists for sits well inside it at any zoom.
#
# Solid lines and corner dots come out pixel-identical this way. The dotted and
# dashed styles restart their dash phase at each repeat rather than carrying it
# the length of the line: a one- or two-pixel shift in the rhythm, once every
# coarse block, landing on the coarse line that crosses there.
# The phase is texture rather than information, so it is not worth a cell sized to
# the lowest common multiple of the two periods — that is up to nine times the
# area, which would push every ordinary zoom back onto the slow path.
GRID_PATTERN_MAX = 1024


class _GridPattern:
    """One period of the lattice, ready to tile, keyed by what shapes it.

    ``top``/``left`` are the canvas's own first row and column, which the tiling
    cannot supply: the lattice is periodic, so a repeat that paints the coarse
    line at *x = period* paints one at *x = 0* too — and the image's left edge
    carries no grid line. So those two lines are held separately, each the cell's
    edge with the origin line taken out, and laid down after the tiling. They are
    what keeps every line's first pixel where a single stroke would put it.
    """

    __slots__ = ("key", "pixmap", "top", "left")

    def __init__(
        self,
        key: tuple,
        pixmap: QPixmap,
        top: QPixmap | None = None,
        left: QPixmap | None = None,
    ) -> None:
        self.key = key
        self.pixmap = pixmap
        self.top = top
        self.left = left


class Canvas(PanZoomSurface, QWidget):
    # (anchor slot, current slot) — emitted on press and whenever a drag
    # reaches another slot. The anchor stays the pressed slot, so the window
    # can grow/shrink the range live; a plain click emits (slot, slot).
    slots_selected = Signal(int, int)
    # Where a **tile-mode** left press landed, in image pixels — the same press
    # ``slots_selected`` reports as a slot, said again more precisely. What needs
    # it is the sprite object, whose subsprites sit at signed pixel offsets and
    # overlap: one 8x8 square of the sheet routinely holds pieces of three of
    # them, so the slot cannot say which was clicked and only the pixel can
    # (:func:`~celpix.pipeline.pipeline.subsprite_at`). Press only, not the drag:
    # it identifies a thing rather than sweeping a range.
    pixel_picked = Signal(int, int)  # x, y — image pixels
    # ARGB sampled under the cursor while the eyedropper is armed. The rendered
    # image is sampled rather than the palette, so the value is right for any
    # view — indexed through a palette row, or a direct-color codec with no
    # palette at all. ``object``, not ``int``: Qt's int is 32-bit *signed*, and
    # any ARGB with alpha >= 0x80 overflows it.
    color_picked = Signal(object)
    # Pixel-mode gestures, in **image pixel** coordinates (not tile slots). The
    # controller (PixelEditMixin) reads the button to tell left-draw from a
    # right-click eyedropper. Emitted only in EditMode.PIXEL; tile mode still
    # uses slots_selected.
    pixel_pressed = Signal(int, int, object)  # x, y, Qt.MouseButton
    pixel_moved = Signal(int, int)  # x, y — while the left button is held
    pixel_released = Signal(int, int)  # x, y — the drag's final pixel
    # A left double-click in pixel mode, at the pixel under the cursor. The
    # controller decides what it means (the Select tool takes the whole tile).
    pixel_double_clicked = Signal(int, int)  # x, y
    # Rearrange-tool gestures, in window slots. Emitted only while the tool is
    # armed (:meth:`set_rearranging`) — dragging a tile to a new *display*
    # position is neither a tile selection nor a paint stroke, so it gets its own
    # gesture rather than overloading one of theirs. ``dropped``
    # carries the slot released on; ``cancelled`` means the gesture ended with no
    # destination (Esc, a right press mid-drag, or a release off the image).
    rearrange_started = Signal(int)  # slot pressed
    rearrange_moved = Signal(int)  # slot dragged over
    rearrange_dropped = Signal(int)  # slot released on
    rearrange_cancelled = Signal()
    # Stamp-tool gestures, in window slots. Emitted only while the tool is armed
    # (:meth:`set_stamping`) — laying a tile into a cell is neither a selection
    # nor a paint stroke, so like the rearrange tool it gets its own gesture
    # rather than overloading one of theirs. ``stamp_pressed`` carries the button,
    # because the two do opposite things: left lays the held tile down, right
    # picks the one already there. A left drag keeps emitting ``stamp_moved`` so
    # the tool paints like a pencil, and ``stamp_finished`` closes the stroke —
    # the whole drag is one undoable step, not one per cell crossed.
    stamp_pressed = Signal(int, object)  # slot, Qt.MouseButton
    stamp_moved = Signal(int)  # slot dragged over, left button held
    stamp_finished = Signal()  # the left drag ended
    # The slot under the pointer moved while the tool is armed (None off the
    # canvas). The controller re-renders the held-tiles ghost from it where the
    # landing depends on the cell it would cover — a sheet pick inherits the
    # target's attributes, so an honest preview has to know the target.
    stamp_hovered = Signal(object)  # slot: int | None
    # A right *drag* while the stamp tool is armed: the two corner slots of the
    # rectangle of cells it swept. The single-cell right click stays a
    # ``stamp_pressed`` — which one it was is only knowable on release, so the
    # pick reports there rather than on the press.
    stamp_area_picked = Signal(int, int)  # anchor slot, far slot
    # The same stamp gestures in **image pixels**, while the canvas is told to
    # report them so (:meth:`set_stamp_in_pixels`) — a sprite map, whose pieces
    # sit at signed pixel offsets and are not on the slot grid, so a slot could
    # not say which piece a press is on. A set of their own rather than the
    # ``pixel_*`` triple: pixel mode's handlers listen there and paint, and a
    # piece drag reaching them would be read as a pen stroke. Each mirrors its
    # slot twin's rule — the right press reports on release, as a click or as
    # the band it swept — with one addition the slot gestures never needed:
    # ``stamp_pixel_cancelled`` says a left drag ended with nothing to commit (a
    # right press during it, :meth:`cancel_drag`, or the tool disarming), since
    # a dragged piece, unlike a stamp stroke, lands only on release.
    stamp_pixel_pressed = Signal(int, int, object)  # x, y, Qt.MouseButton
    stamp_pixel_moved = Signal(int, int)  # x, y — left held, clamped to the image
    stamp_pixel_released = Signal(int, int)  # x, y — the left drag's last pixel
    stamp_pixel_area_picked = Signal(int, int, int, int)  # x0, y0, x1, y1 inclusive
    stamp_pixel_hovered = Signal(object)  # (x, y) | None, no button held
    stamp_pixel_cancelled = Signal()
    # A pan-drag step, in logical pixels: how far to shift the view. The
    # window feeds it to the scroll bars, which clamp it so the image can't be
    # dragged off screen. Emitted in either edit mode.
    pan_requested = Signal(int, int)  # dx, dy
    # A wheel-zoom request: a signed zoom step and the cursor's position on
    # the canvas. The window steps the zoom control and re-anchors the view so the
    # pixel under the cursor stays put. Emitted in either edit mode.
    zoom_requested = Signal(int, object)  # steps, QPointF cursor pos (widget)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image = QImage()
        # The Zoom level: screen pixels per image pixel. A float only because of
        # the one reducing level (:data:`~celpix.ui.widgets.ZOOM_LEVELS`).
        #
        # Nothing below reads it directly: what reaches the screen is this made
        # whole in physical pixels and times the pixel aspect, per axis, and
        # :attr:`~celpix.ui.widgets.PanZoomSurface._zoom_x` is where they meet —
        # in logical pixels, which every geometry built from it is rounded to at
        # the point of use. Equal to this on a square pixel and an unscaled
        # screen, which is what leaves an ordinary view drawing as it did.
        self._zoom: float = 4.0
        # The backing region and what it was derived from (:meth:`_background_region`).
        # Physical pixels, like everything drawn on the art's edges.
        self._background_memo: tuple[object, QRegion | None] | None = None
        self._show_grid = False
        self._grid_mode = GridMode.TILE
        self._block_grid = False
        self._grid_style = GridStyle.LINE
        # One palette row per visible slot, or None when the labels are
        # off. Set by the render cycle from the same rows the pinned-colour
        # biases are built from, so the number and the recolour can never
        # disagree about which row a tile is on.
        self._palette_rows: list[int | None] | None = None
        # The tile each tilemap cell names, by slot, or None when the labels are
        # off (:meth:`set_tile_ids`). Only a cell's first slot carries a number,
        # so a metatile is labelled once.
        self._tile_ids: list[int | None] | None = None
        # The largest of them, kept with the list because the fit test reads it
        # per repaint and the list is tens of thousands long (:meth:`set_tile_ids`).
        self._widest_tile_id = 0
        # A fontmap's line ends, by the slot each one's cell starts at
        # (:meth:`set_line_ends`). Empty for every other kind of document.
        self._line_ends: frozenset[int] = frozenset()
        # The invisible-attribute badges, by the slot each cell starts at, or
        # None when the overlay is off (:meth:`set_cell_attrs`).
        self._cell_attrs: list[int | None] | None = None
        self._tile_w = 8
        self._tile_h = 8
        # Arrangement placement (block grouping / order). 1×1 is plain row-major,
        # so every mapping below reduces to the simple form.
        self._block_cols = 1
        self._block_rows = 1
        self._block_order = "row"
        self._selected_slots: frozenset[int] = frozenset()
        self._selection_as_rect = False
        self._drag_anchor: int | None = None
        self._drag_slot: int | None = None  # last emitted, to skip no-op moves
        # Eyedropper: while armed, a press samples a color instead of selecting
        # tiles (see :meth:`set_eyedropper`).
        self._eyedropper = False
        # Pixel-editing mode: while set to PIXEL the mouse paints pixels (via the
        # pixel_* signals) instead of selecting tiles, and the marquee/float
        # overlays below are painted. Tile mode is the default and unchanged.
        self._edit_mode = EditMode.TILE
        self._pixel_dragging = False
        self._last_pixel: tuple[int, int] | None = None  # skip no-op drag emits
        # Right-button eyedropper drag: while a right press is held it keeps
        # sampling the color under the cursor (a re-emitted right press per new
        # pixel), so the picker can be swept rather than clicked pixel by pixel.
        self._sampling = False
        self._last_sample: tuple[int, int] | None = None
        # Overlays the controller drives while editing pixels: a pixel-space
        # rectangle marquee, and a floating selection (a lifted image the user is
        # dragging) shown at a pixel position. Both are drawn over the base image.
        self._marquee: QRect | None = None
        self._float_image: QImage | None = None
        self._float_pos = (0, 0)
        # The picked subsprites' boxes, in image pixels (:meth:`set_pick_outline`),
        # or None with none picked. A pixel-space overlay drawn in **tile** mode,
        # which is the one thing separating it from the marquee above: what it
        # outlines is not on the slot grid the tile selection is made of.
        self._pick_outline: list[QRect] | None = None
        # Image pixels where a sprite frame's object origin falls, one per frame
        # slot (:meth:`set_origin_marks`), and the frame box around each.
        self._origin_marks: tuple[tuple[int, int], ...] = ()
        self._origin_extent: tuple[int, int, int, int] | None = None
        # Rearrange tool: like the eyedropper and the pan it is a modal flag the
        # mouse handlers check before the mode split (it is armed over tile mode,
        # never together with pixel mode). ``_rearrange_slot`` is the last slot
        # reported during a drag, so crossing within one tile emits nothing.
        self._rearranging = False
        self._rearrange_drag = False
        self._rearrange_slot: int | None = None
        # Stamp tool: the same shape as the rearrange flags above — a modal flag
        # checked before the mode split, a drag in progress, and the last slot
        # reported so crossing within one cell emits nothing. Armed over tile
        # mode and never together with either of the other two.
        self._stamping = False
        self._stamp_drag = False
        self._stamp_slot: int | None = None
        # The right button's pick drag: the pressed slot and the one last swept
        # to. Whether it was a click (one cell) or an area is decided on release,
        # so nothing is emitted until then; while it is open the covered
        # rectangle is outlined instead of the preview below.
        self._stamp_picking = False
        self._stamp_pick_anchor: int | None = None
        self._stamp_pick_slot: int | None = None
        # The held tiles rendered ready to land, shown over the hovered cell
        # while the stamp tool is armed — the pen preview at cell scale. The
        # controller renders it (only it knows the colours a stamp lands in);
        # the canvas only anchors it on the cell under the pointer.
        self._stamp_preview: QImage | None = None
        # The stamp gestures' snapping unit in tiles, where it is not the
        # arrangement's block — a stamped chain places whole stamps while its
        # block stays one cell (:meth:`set_stamp_unit`). (0, 0) falls back to
        # the block, which is every other document.
        self._stamp_unit: tuple[int, int] = (0, 0)
        # The last slot reported over :attr:`stamp_hovered`, so every mouse
        # move does not re-announce the same cell (:meth:`_report_stamp_hover`).
        self._stamp_hover_slot: int | None = None
        # The stamp gestures in image pixels instead of slots
        # (:meth:`set_stamp_in_pixels`), and their own drag state beside the
        # slot one: the last pixel a left drag reported, the right drag's two
        # corner pixels, and the last pixel reported over hover.
        self._stamp_in_pixels = False
        self._stamp_pixel: tuple[int, int] | None = None
        self._stamp_pick_from: tuple[int, int] | None = None
        self._stamp_pick_to: tuple[int, int] | None = None
        self._stamp_hover_at: tuple[int, int] | None = None
        # Where the controller has placed the stamp ghost, in image pixels, or
        # None to anchor it on the hovered unit (:meth:`set_stamp_preview`).
        self._stamp_preview_at: tuple[int, int] | None = None
        # Pixel-space drop outlines (:meth:`set_drop_rects`), and whether the
        # drop they mark may land — the slot target's pair, for boxes that are
        # not on the slot grid.
        self._drop_rects: tuple[QRect, ...] = ()
        self._drop_rects_valid = True
        # Where a rearrange drag would land, and whether it may: the controller
        # decides (a drop that would overlap its own source is refused), the
        # canvas only draws it.
        self._drop_slots: frozenset[int] = frozenset()
        self._drop_valid = True
        # How many of the image's tile slots hold real data. When the stream ends
        # mid-row the trailing slots of the bottom row are padding, not tiles, so
        # they are painted as background rather than drawn (None = the whole image
        # is data).
        self._filled_tiles: int | None = None
        # Paint preview: the pen color a drawing tool would lay down, shown as a
        # single pixel under the pointer so the target is visible at any zoom (the
        # cursor hotspot alone doesn't say *which* pixel). ``None`` while no
        # drawing tool is armed; the hovered pixel is tracked only while it is set.
        self._preview_color: QColor | None = None
        self._hover_pixel: tuple[int, int] | None = None
        # The tiled lattice cell, rebuilt whenever the style/zoom/tile size that
        # shapes it changes (see :data:`GRID_PATTERN_MAX`).
        self._grid_pattern: _GridPattern | None = None
        # Hover needs move events with no button held.
        self.setMouseTracking(True)
        self._update_size()

    def set_image(self, image: QImage) -> None:
        self._image = image
        self._update_size()

    def set_filled_tiles(self, count: int | None) -> None:
        """Mark how many leading tile slots of the image are real data.

        The rest — a contiguous run at the end of the bottom row, since tiles are
        a linear stream — render as empty canvas so they don't imply data past the
        file's end.
        """
        self._filled_tiles = count
        self.update()

    def set_zoom(self, zoom: float) -> None:
        self._zoom = max(ZOOM_LEVELS[0], float(zoom))
        self._update_size()

    def set_grid(
        self, show: bool, mode: GridMode = GridMode.TILE, block_grid: bool = False
    ) -> None:
        """Set whether a lattice is drawn, at what scale, and on what structure.

        ``mode`` and ``block_grid`` are kept even while ``show`` is off, so the
        switch restores the grid the user last had rather than a default one.
        ``block_grid`` claims the structural (blue) level for the arrangement's
        block size (:meth:`set_arrangement`), in either mode — displacing the
        8×8-tile square the tile grid uses without it, and the tile the pixel
        grid does.
        """
        self._show_grid = show
        self._grid_mode = mode
        self._block_grid = block_grid
        self.update()

    def set_palette_rows(self, rows: list[int | None] | None) -> None:
        """Label each slot with the palette row it **names**, or stop
        labelling.

        Indexed by slot, like the selection: slot 0 is the window's first tile. A
        slot that names no row of its own is ``None`` and carries no number — on
        a pixel document the overlay exists to pick the pinned few out of a
        window, so numbering the rest says nothing. That has to be stated by the
        caller and cannot be inferred here: a row is a row, and "pinned to the
        row the view is already on" is a pin like any other
        (``docs/design/palette-editing.md``).

        A tilemap fills it from its **cells**, which name a row each; one number
        per cell, so a metatile's other slots are ``None`` for the reason
        :meth:`set_tile_ids`' are.
        """
        self._palette_rows = rows
        self.update()

    def set_tile_ids(self, ids: list[int | None] | None) -> None:
        """Label each cell with the tile it names, or stop labelling.

        Indexed by **slot** like :meth:`set_palette_rows`, so the two overlays
        address the same space — but a tilemap cell can cover several tiles, and
        one number per cell is the point. The entries for a cell's other slots
        are ``None``, and only its first carries the id.

        ``None`` for the whole list turns the overlay off, and is what every
        document that has no named tiles passes: a pixel tile *is* its position,
        which the position bar already says.

        The **widest** id is measured here rather than at paint time. It decides
        whether the numbers fit in a cell at all (:meth:`_paint_tile_ids`), and
        it is a fact about the list: scanning the whole map for it on every
        repaint would put back the per-slot cost the paint loop just shed — and
        answering it from the exposed band instead would let the overlay come and
        go as the widest number scrolled past.
        """
        self._tile_ids = ids
        self._widest_tile_id = max(
            (value for value in ids or () if value is not None), default=0
        )
        self.update()

    def set_cell_attrs(self, marks: list[int | None] | None) -> None:
        """Badge the cells whose invisible attributes are set, or stop.

        Indexed by the **slot the cell starts at**, like :meth:`set_tile_ids`'
        numbers; each entry is a bit mask of :data:`ATTR_PRIORITY_BIT` and
        :data:`ATTR_FLAGS_BIT`, ``None`` for a cell with neither and for a
        cell's other slots. ``None`` for the whole list turns the overlay off.

        The two fields are the ones the picture cannot show: priority is
        carried and never rendered, and ``flags`` are bits celPix does not
        interpret — so without the badge, editing either is blind.
        """
        self._cell_attrs = marks
        self.update()

    def set_line_ends(self, slots: frozenset[int]) -> None:
        """Mark the cells a fontmap's lines end on, or clear the marks.

        Indexed by the **slot the cell starts at**, like :meth:`set_tile_ids`'
        numbers, and drawn down that cell's trailing edge — where the line stops.

        A fontmap's line structure is content: the cart's own strings end where
        these say, and the canvas otherwise draws a run of letter tiles with nothing to
        show for it. That is why this has no switch of its own, unlike the two
        label overlays: it is never on where there is nothing to say, and where
        there is, it is the picture's only account of the thing the entry exists
        to edit.
        """
        self._line_ends = slots
        self.update()

    def set_grid_style(self, style: GridStyle) -> None:
        self._grid_style = style
        self.update()

    def set_tile_size(self, width: int, height: int) -> None:
        self._tile_w = max(1, width)
        self._tile_h = max(1, height)
        self.update()

    def set_arrangement(
        self, block_columns: int, block_rows: int, block_order: str
    ) -> None:
        """Set how linear tile slots map to canvas cells (block grouping).

        Click-mapping, selection, and past-end backgrounding all follow this so a
        blocked view stays interactive; a 1×1 block is the plain row-major default.
        """
        self._block_cols = max(1, block_columns)
        self._block_rows = max(1, block_rows)
        self._block_order = block_order
        self.update()

    def set_selection(
        self, slots: Iterable[int] | None, *, as_rect: bool = False
    ) -> None:
        """Highlight this set of window slots (``None``/empty clears it).

        ``as_rect`` says the slots were picked as a cell *rectangle*, which is
        the only selection outlined as a single box. A linear run stays drawn as
        one box per row even when it happens to fill a rectangle, so the shape on
        screen always tells the user which mode made it.
        """
        self._selected_slots = frozenset(slots or ())
        self._selection_as_rect = as_rect
        self.update()

    def set_eyedropper(self, on: bool) -> None:
        """Arm/disarm color sampling; while armed, clicks don't select tiles.

        Suppressing selection matters: the eyedropper is driven from the color
        editor, and moving the tile selection underneath it would reload the
        palette in Offset mode — changing the very colors being edited.
        """
        if self._eyedropper == on:
            return
        self._eyedropper = on
        if on:
            self._drag_anchor = self._drag_slot = None
        self._apply_cursor()

    def set_edit_mode(self, mode: EditMode) -> None:
        """Switch between tile selection and pixel painting.

        Leaving pixel mode drops any transient drag and the overlays, so a
        half-made stroke or floating selection can't linger under tile editing.
        The cross cursor marks the paint surface; tile mode restores the default.
        """
        if self._edit_mode == mode:
            return
        self._edit_mode = mode
        self._pixel_dragging = False
        self._last_pixel = None
        self._sampling = False
        self._last_sample = None
        if mode is not EditMode.PIXEL:
            self._marquee = None
            self._float_image = None
            self._preview_color = None  # nothing paints in tile mode
            self._hover_pixel = None
        self._apply_cursor()
        self.update()

    def set_rearranging(self, on: bool) -> None:
        """Arm/disarm the rearrange tool.

        Modal over the mouse while armed, like the pan and the eyedropper: a left
        press picks a tile up to move where it is *shown*, so it must not also
        select tiles or paint — selecting moves to the right button instead.
        Toggling abandons any drag in progress — the controller is told, so a
        half-made move can't leave a float behind — and drops the selection drag
        with it, since the button it belongs to changes either way.
        """
        if self._rearranging == on:
            return
        self._rearranging = on
        if not on and self._rearrange_drag:
            self._end_rearrange_drag()  # clears the drag and its hovered slot
            self.rearrange_cancelled.emit()
        self._drag_anchor = self._drag_slot = None
        self._apply_cursor()
        self.update()

    def set_stamping(self, on: bool) -> None:
        """Arm/disarm the stamp tool.

        Modal over the mouse while armed, like the rearrange tool: a left press
        lays a tile into the cell under it and a right press picks the one
        already there, so neither button is left to select tiles with. Toggling
        ends any stroke in progress — the controller is told, so a half-made
        drag is committed rather than stranded — and drops the selection drag
        with it, both buttons having changed meaning.
        """
        if self._stamping == on:
            return
        self._stamping = on
        if not on and self._stamp_drag:
            self._close_stamp_drag()
        if not on:
            # A half-made pick drag dies with the tool; it was never reported.
            self._end_stamp_pick()
            self._stamp_hover_slot = self._stamp_hover_at = None
        self._drag_anchor = self._drag_slot = None
        self._apply_cursor()
        self.update()

    def _end_stamp_drag(self) -> None:
        self._stamp_drag = False
        self._stamp_slot = None
        self._stamp_pixel = None

    def _close_stamp_drag(self) -> None:
        """End a left stamp drag the pointer did not end, and say so.

        The two reports differ for the reason the gestures do: a stamp stroke
        has laid every cell it crossed already, so it is *finished* and kept,
        where a dragged piece lands only on release and an ended drag has
        nothing to land — it is *cancelled*.
        """
        in_pixels = self._stamp_in_pixels
        self._end_stamp_drag()
        if in_pixels:
            self.stamp_pixel_cancelled.emit()
        else:
            self.stamp_finished.emit()

    def _end_stamp_pick(self) -> None:
        self._stamp_picking = False
        self._autoscroll_stop()
        self._stamp_pick_anchor = self._stamp_pick_slot = None
        self._stamp_pick_from = self._stamp_pick_to = None

    def cancel_drag(self) -> None:
        """Forget a left drag in progress without reporting its end.

        For the controller abandoning a pixel or stamp gesture mid-drag (an undo
        or an entry switch under a held button): the pointer's further moves and
        its release then report nothing, so the abandoned gesture cannot be
        resumed or committed by them.

        A stamp drag reported in pixels is the one that *is* told
        (``stamp_pixel_cancelled``): what it carries is a float over the sheet,
        and the handler that put it up is the one that has to take it down.
        """
        self._pixel_dragging = False
        self._last_pixel = None
        if self._stamp_in_pixels and self._stamp_drag:
            self._end_stamp_drag()
            self.stamp_pixel_cancelled.emit()
            return
        self._end_stamp_drag()

    def set_stamp_in_pixels(self, on: bool) -> None:
        """Report the stamp gestures in image pixels (the ``stamp_pixel_*``
        signals) rather than slots.

        For a sprite map, whose pieces sit at pixel offsets no slot names; the
        controller sets it with the document, beside :meth:`set_stamp_unit`. A
        gesture open across the switch is closed the way disarming closes it,
        since its press was reported in the other unit.
        """
        if self._stamp_in_pixels == on:
            return
        if self._stamp_drag:
            self._close_stamp_drag()
        self._end_stamp_pick()
        self._stamp_in_pixels = on
        self._stamp_hover_slot = self._stamp_hover_at = None
        self.update()

    def set_stamp_preview(
        self, image: QImage | None, at: tuple[int, int] | None = None
    ) -> None:
        """Arm the stamp preview: ``image`` shown over the hovered cell.

        The controller passes the held tiles already rendered — it alone knows
        which tiles are held and what colours they land in — so the canvas only
        anchors the picture on the cell under the pointer (``None`` disarms it).

        ``at`` places the picture's top-left at that image pixel instead: a
        piece dropped on a sprite map lands where the controller's snap puts
        it, which no cell of the slot grid describes.
        """
        self._stamp_preview = None if (image is None or image.isNull()) else image
        self._stamp_preview_at = at if self._stamp_preview is not None else None
        if self._stamp_preview is None and self._preview_color is None:
            self._hover_pixel = None
        self.update()

    def set_stamp_unit(self, across: int, down: int) -> None:
        """Size the stamp gestures' unit: ``across`` x ``down`` **tiles**.

        What one press places and one pick rectangle counts in. It is the
        arrangement's block on every ordinary tilemap — pass ``(0, 0)`` and the
        block answers — but a stamped chain places whole stamps while its block
        stays one cell, and the three gestures that speak in units have to say
        the stamp: the pick rectangle snaps to it, a drag inside one is a click
        on it, and the hover preview anchors on its corner. The controller says
        which, because only it knows the format (``stamp_tool.py`` reads the
        same unit for what a release lifts and a press lays).
        """
        unit = (max(0, across), max(0, down))
        if unit != self._stamp_unit:
            self._stamp_unit = unit
            self.update()

    def set_drop_target(
        self, slots: Iterable[int] | None, *, valid: bool = True
    ) -> None:
        """Outline where a rearrange drag would land; ``valid`` says it may.

        Driven entirely by the controller — whether a drop is legal depends on
        the rearrangement, which the canvas has no business knowing.
        """
        self._drop_slots = frozenset(slots or ())
        self._drop_valid = valid
        self.update()

    def set_drop_rects(
        self, rects: Sequence[QRect] | None, *, valid: bool = True
    ) -> None:
        """Outline pixel-space drop boxes; ``valid`` says the drop may land.

        :meth:`set_drop_target` for what is not on the slot grid — a sprite
        piece's box sits at any pixel — in the same band and the same refused
        colour. ``None`` clears it.
        """
        self._drop_rects = tuple(rects or ())
        self._drop_rects_valid = valid
        self.update()

    def _end_rearrange_drag(self) -> None:
        self._rearrange_drag = False
        self._rearrange_slot = None
        self._float_image = None
        self._drop_slots = frozenset()

    def _pan_cursor(self) -> Qt.CursorShape | None:
        """The cursor with no pan armed: cross on the paint/eyedrop surface, the
        move arrows while a tile is carried, the widget's own otherwise."""
        if self._rearranging:
            return Qt.CursorShape.SizeAllCursor
        if self._stamping:
            # The cross the paint surface uses: a stamp is a pencil over cells,
            # and what it needs marked is which cell the pointer is on.
            return Qt.CursorShape.CrossCursor
        if self._edit_mode is EditMode.PIXEL or self._eyedropper:
            return Qt.CursorShape.CrossCursor
        return None

    def _has_content(self) -> bool:
        return not self._image.isNull()

    def set_paint_preview(self, color: QColor | None) -> None:
        """Arm the one-pixel paint preview in ``color`` (``None`` disarms it).

        The controller passes the pen's colour whenever a drawing tool is armed, so
        the canvas need not know which tool is active or how a pen resolves — only
        what colour to show under the pointer.
        """
        if self._preview_color == color:
            return
        self._preview_color = color
        if color is None:
            self._hover_pixel = None
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: ANN001 — Qt override
        # The pointer left the canvas: no pixel is targeted any more.
        super().leaveEvent(event)
        if self._hover_pixel is not None:
            self._hover_pixel = None
            self.update()
        if self._stamping:
            if self._stamp_in_pixels:
                self._report_stamp_pixel_hover(None)
            else:
                self._report_stamp_hover(None)

    def _wants_hover(self) -> bool:
        """Whether anything on screen follows the pointer between clicks —
        the pen preview's colour, or the stamp tool's held tiles."""
        return self._preview_color is not None or (
            self._stamping and self._stamp_preview is not None
        )

    def _track_hover(self, pos: QPointF) -> None:
        """Follow the pixel under the pointer while a preview is armed."""
        pixel = self._pixel_at(pos) if self._wants_hover() else None
        if pixel != self._hover_pixel:
            self._hover_pixel = pixel
            self.update()
        if self._stamping and not self._stamp_in_pixels:
            # The pixel report is the move handler's: it is made with no button
            # held, which only the event knows (:meth:`_stamp_pixel_move`).
            self._report_stamp_hover(self._slot_at(pos) if pixel is not None else None)

    def _report_stamp_hover(self, slot: int | None) -> None:
        """Tell the controller which slot the stamp ghost sits over, once per
        change — every mouse move lands here, and the signal re-renders."""
        if slot != self._stamp_hover_slot:
            self._stamp_hover_slot = slot
            self.stamp_hovered.emit(slot)

    def _report_stamp_pixel_hover(self, pixel: tuple[int, int] | None) -> None:
        """:meth:`_report_stamp_hover` in image pixels, once per new pixel."""
        if pixel != self._stamp_hover_at:
            self._stamp_hover_at = pixel
            self.stamp_pixel_hovered.emit(pixel)

    def set_marquee(self, rect: QRect | None) -> None:
        """Show a pixel-space rectangle marquee (``None`` clears it)."""
        self._marquee = rect
        self.update()

    def set_pick_outline(self, rects: QRect | Sequence[QRect] | None) -> None:
        """Outline pixel-space rects that are not slots (``None`` clears them).

        The picked subsprites, and only those — one rect or several, one per
        piece picked: what is drawn on a sprite object does not sit on the slot
        grid, so the tile selection's own highlight cannot describe it. Drawn in
        the **structural** colour rather than the selection's white, the same
        distinction the tile source panel's two rings make — the white square is
        where the user clicked, this is what the click resolved to.
        """
        if isinstance(rects, QRect):
            rects = [rects]
        self._pick_outline = list(rects) if rects else None
        self.update()

    def set_origin_marks(
        self,
        points: Sequence[tuple[int, int]] | None,
        extent: tuple[int, int, int, int] | None = None,
    ) -> None:
        """Mark object origins: the two axis lines through each image pixel,
        drawn across its frame — ``extent`` is the frame box relative to the
        origin, ``(left, top, width, height)``, the same for every mark.

        A sprite frame's offsets are measured from an origin the sheet does not
        otherwise show, and where it sits is the game's convention — centre,
        top-left, bottom-centre — so nothing else on screen can say it. A
        reading aid about structure, in the grid's structural colour, but on its
        own switch rather than the grid's (the Frame bar's Origin box), since it
        is wanted while offsets are being edited and is clutter otherwise.
        ``None`` clears them.
        """
        marks = tuple(points or ())
        if marks != self._origin_marks or extent != self._origin_extent:
            self._origin_marks = marks
            self._origin_extent = extent
            self.update()

    def set_float(self, image: QImage | None, x: int = 0, y: int = 0) -> None:
        """Show a floating selection ``image`` at image-pixel ``(x, y)``.

        The lifted pixels the user is dragging, painted (nearest-neighbour, at
        the current zoom) over the base image with a selection outline, so the
        float reads as hovering above the canvas until it is set down.
        """
        self._float_image = None if (image is None or image.isNull()) else image
        self._float_pos = (x, y)
        self.update()

    def _pixel_at(self, pos: QPointF, clamp: bool = False) -> tuple[int, int] | None:
        """The image pixel under ``pos``; None outside (unless ``clamp``).

        ``clamp`` snaps an outside position to the nearest edge pixel — a drag
        that leaves the widget keeps painting to the boundary, like the tile
        selection's own clamp.
        """
        if self._image.isNull():
            return None
        # Negative just outside the top-left (``_image_pixel`` does not
        # truncate toward 0), so the caller can reject or clamp it rather than
        # paint on the edge column.
        px, py = self._image_pixel(pos)
        if clamp:
            px = max(0, min(px, self._image.width() - 1))
            py = max(0, min(py, self._image.height() - 1))
        elif not (0 <= px < self._image.width() and 0 <= py < self._image.height()):
            return None
        return px, py

    def _color_at(self, pos: QPointF) -> int | None:
        """ARGB of the rendered pixel under ``pos``; None outside the image."""
        pixel = self._pixel_at(pos)
        return None if pixel is None else self._image.pixel(*pixel) & 0xFFFFFFFF

    def _columns(self) -> int:
        # The composed image is exactly columns * tile_w wide, so the count is
        # recoverable without the canvas holding view state.
        return max(1, self._image.width() // self._tile_w)

    def _rows(self) -> int:
        return max(1, self._image.height() // self._tile_h)

    def _layout(self) -> BlockLayout:
        return BlockLayout(
            self._columns(), self._block_cols, self._block_rows, self._block_order
        )

    def _exposed_slots(self, exposed: QRect) -> range:
        """The slots whose **block row** ``exposed`` touches, in slot order.

        What the per-cell overlays loop over instead of the whole window. A slot
        does not sit where its number says under a block arrangement, but the
        mapping is periodic: one block row is
        :attr:`~celpix.core.arrangement.BlockLayout.slots_per_block_row` slots
        wide however its cells are ordered inside it, so a band of rows is still
        a contiguous band of slots. That is what keeps a repaint the cost of what
        is on screen — a metatile map is tens of thousands of slots, and touching
        each one to find out it is off screen took an eighth of a second per
        repaint (:meth:`~celpix.ui.widgets.PanZoomSurface._exposed_rows`).
        """
        layout = self._layout()
        first, stop = self._exposed_rows(
            exposed, self._tile_h * max(1, self._block_rows)
        )
        period = layout.slots_per_block_row
        return range(first * period, stop * period)

    def _slot_at(self, pos: QPointF, clamp: bool = False) -> int | None:
        """The window slot under ``pos``; None when outside the image (or a
        block-grid gap cell that holds no tile).

        ``clamp`` snaps an outside position to the nearest edge slot instead —
        a drag that leaves the widget keeps extending to the boundary.
        """
        pixel = self._pixel_at(pos, clamp)
        if pixel is None:
            return None
        return self._layout().pos_to_slot(
            pixel[0] // self._tile_w, pixel[1] // self._tile_h
        )

    def mousePressEvent(self, event) -> None:  # noqa: ANN001 — Qt override
        # Panning is modal: a left press while space is held, or a middle press
        # at any time, grabs the view and neither selects nor paints. Checked
        # first so it wins over every gesture.
        if self._pan_press(event):
            return
        # The color-editor eyedropper (armed from outside) samples a rendered
        # ARGB in either mode and swallows the press — it must reach the canvas
        # even while pixel editing, so it is handled before the mode split.
        if (
            self._eyedropper
            and event.button() == Qt.MouseButton.LeftButton
            and not self._image.isNull()
        ):
            argb = self._color_at(event.position())
            if argb is not None:
                self.color_picked.emit(argb)
            event.accept()
            return
        # The rearrange tool owns the mouse while it is armed, so it sits above
        # the mode split alongside the pan/eyedropper.
        if self._rearranging and not self._image.isNull():
            self._rearrange_press(event)
            super().mousePressEvent(event)
            return
        # The stamp tool owns the mouse the same way, and sits beside it: both
        # are armed over tile mode and neither can be armed with the other.
        if self._stamping and not self._image.isNull():
            self._stamp_press(event)
            super().mousePressEvent(event)
            return
        if self._edit_mode is EditMode.PIXEL:
            self._pixel_press(event)
            super().mousePressEvent(event)
            return
        if event.button() == Qt.MouseButton.RightButton and not self._image.isNull():
            # The context menu acts on the selection, so a right-click outside
            # it moves the selection there first (the usual file-manager rule);
            # inside it, the existing range is kept so a multi-tile selection
            # survives being right-clicked.
            slot = self._slot_at(event.position())
            if slot is not None and slot not in self._selected_slots:
                self.slots_selected.emit(slot, slot)
        if event.button() == Qt.MouseButton.LeftButton and not self._image.isNull():
            slot = self._slot_at(event.position())
            if slot is not None:
                self._drag_anchor = self._drag_slot = slot
                self._autoscroll_press(event.globalPosition())
                self.slots_selected.emit(slot, slot)
                pixel = self._pixel_at(event.position())
                if pixel is not None:
                    self.pixel_picked.emit(*pixel)
        # Let the default handling run too so ClickFocus keeps focusing us.
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: ANN001 — Qt override
        """Report a left double-click as a pixel, in pixel mode only.

        Qt delivers press → release → *double-click* → release, so a drag is
        already under way by the time this arrives. It is ended here: the
        double-click replaces that gesture, and leaving the drag live would let
        any jitter before the final release resize what the double-click picked.
        """
        if (
            self._edit_mode is EditMode.PIXEL
            and event.button() == Qt.MouseButton.LeftButton
            and not self._pan_active
            and not self._eyedropper
        ):
            pixel = self._pixel_at(event.position())
            if pixel is not None:
                self._pixel_dragging = False
                self._last_pixel = None
                self.pixel_double_clicked.emit(pixel[0], pixel[1])
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: ANN001 — Qt override
        if self._pan_move(event):
            return
        self._track_hover(event.position())
        if self._rearranging:
            self._rearrange_move(event)
            super().mouseMoveEvent(event)
            return
        if self._stamping:
            self._stamp_move(event)
            super().mouseMoveEvent(event)
            return
        if self._edit_mode is EditMode.PIXEL:
            self._pixel_move(event)
            super().mouseMoveEvent(event)
            return
        if (
            self._drag_anchor is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self._track_slot(
                event.position(), "_drag_slot", self._report_drag_selection
            )
            self._autoscroll_follow(event.globalPosition())
        super().mouseMoveEvent(event)

    def _track_slot(
        self,
        pos: QPointF,
        last: str,
        report: Callable[[int], None],
    ) -> None:
        """Follow a drag to the slot under the pointer, reporting each new one.

        Every slot drag here is **clamped** — sliding off the edge keeps aiming at
        the boundary slot rather than dropping the gesture — and reports only a
        slot it has not just reported, which is what keeps a slow drag across one
        cell from re-running its handler per mouse event. ``last`` names the
        attribute that holds the drag's current slot.
        """
        slot = self._slot_at(pos, clamp=True)
        if slot is not None and slot != getattr(self, last):
            setattr(self, last, slot)
            report(slot)

    def _report_drag_selection(self, slot: int) -> None:
        self.slots_selected.emit(self._drag_anchor, slot)

    def _autoscroll_move(self, pos: QPointF) -> None:
        """A selecting drag, re-aimed after the edge follow scrolled the view.

        Only the drags that *select* follow: a selection can be meant to run
        past what is on screen, where a carried tile or a stroke of laid cells
        is aimed at what the user can see.
        """
        if self._stamp_picking:
            self._track_slot(pos, "_stamp_pick_slot", lambda _slot: self.update())
        elif self._drag_anchor is not None:
            self._track_slot(pos, "_drag_slot", self._report_drag_selection)
        else:
            self._autoscroll_stop()

    def mouseReleaseEvent(self, event) -> None:  # noqa: ANN001 — Qt override
        if self._pan_release(event):
            return
        if self._rearranging:
            self._rearrange_release(event)
            super().mouseReleaseEvent(event)
            return
        if self._stamping:
            self._stamp_release(event)
            super().mouseReleaseEvent(event)
            return
        if self._edit_mode is EditMode.PIXEL:
            self._pixel_release(event)
            super().mouseReleaseEvent(event)
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_anchor = self._drag_slot = None
            self._autoscroll_stop()
        super().mouseReleaseEvent(event)

    def _rearrange_press(self, event) -> None:  # noqa: ANN001 — Qt event
        """Pick a tile up (left), or start selecting tiles (right).

        The right button inherits the tile-selection drag while the tool is armed:
        the left one is picking tiles *up*, and a block has to be selected before
        it can be carried as one. It never samples a color and never opens the
        context menu here — the window suppresses that for the same reason.

        Mid-drag it still abandons the move instead, the standard "get me out of
        this drag" escape, since selecting under a tile in the air would leave the
        gesture pinned to a block that is no longer the one selected.
        """
        if event.button() == Qt.MouseButton.RightButton:
            if self._rearrange_drag:
                self._end_rearrange_drag()
                self.rearrange_cancelled.emit()
                self.update()
                return
            slot = self._slot_at(event.position())
            if slot is not None:
                self._drag_anchor = self._drag_slot = slot
                self._autoscroll_press(event.globalPosition())
                self.slots_selected.emit(slot, slot)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        slot = self._slot_at(event.position())
        if slot is None:
            return
        self._rearrange_drag = True
        self._rearrange_slot = slot
        self.rearrange_started.emit(slot)

    def _rearrange_move(self, event) -> None:  # noqa: ANN001 — Qt event
        buttons = event.buttons()
        if self._drag_anchor is not None and buttons & Qt.MouseButton.RightButton:
            # The borrowed selection drag: same growing range as tile mode's, on
            # the button the tool left free.
            self._track_slot(
                event.position(), "_drag_slot", self._report_drag_selection
            )
            self._autoscroll_follow(event.globalPosition())
            return
        if self._rearrange_drag and buttons & Qt.MouseButton.LeftButton:
            self._track_slot(
                event.position(), "_rearrange_slot", self.rearrange_moved.emit
            )

    def _rearrange_release(self, event) -> None:  # noqa: ANN001 — Qt event
        if event.button() == Qt.MouseButton.RightButton:
            self._drag_anchor = self._drag_slot = None
            self._autoscroll_stop()
            return
        if event.button() != Qt.MouseButton.LeftButton or not self._rearrange_drag:
            return
        slot = self._slot_at(event.position(), clamp=True)
        self._end_rearrange_drag()
        if slot is None:
            self.rearrange_cancelled.emit()
        else:
            self.rearrange_dropped.emit(slot)
        self.update()

    def _stamp_press(self, event) -> None:  # noqa: ANN001 — Qt event
        """Lay tiles down (left), or start picking what is there (right).

        The left press is reported at once — laying keeps pace with the pointer.
        The right one is not: a click picks the one cell under it and a drag
        picks the rectangle it sweeps, and which of those the press begins is
        only knowable on release, so the press just opens the gesture and the
        release reports it (:meth:`_stamp_release`).
        """
        if self._stamp_in_pixels:
            self._stamp_pixel_press(event)
            return
        slot = self._slot_at(event.position())
        if slot is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._stamp_drag = True
            self._stamp_slot = slot
            self.stamp_pressed.emit(slot, event.button())
        elif event.button() == Qt.MouseButton.RightButton:
            self._stamp_picking = True
            self._stamp_pick_anchor = self._stamp_pick_slot = slot
            self._autoscroll_press(event.globalPosition())
            self.update()

    def _stamp_move(self, event) -> None:  # noqa: ANN001 — Qt event
        if self._stamp_in_pixels:
            self._stamp_pixel_move(event)
            return
        buttons = event.buttons()
        if self._stamp_picking and buttons & Qt.MouseButton.RightButton:
            # The pick drag: nothing is emitted until release, so all a move
            # does is grow the outlined rectangle.
            self._track_slot(
                event.position(), "_stamp_pick_slot", lambda _slot: self.update()
            )
            self._autoscroll_follow(event.globalPosition())
            return
        if self._stamp_drag and buttons & Qt.MouseButton.LeftButton:
            self._track_slot(event.position(), "_stamp_slot", self.stamp_moved.emit)

    def _stamp_release(self, event) -> None:  # noqa: ANN001 — Qt event
        if self._stamp_in_pixels:
            self._stamp_pixel_release(event)
            return
        if event.button() == Qt.MouseButton.RightButton:
            if not self._stamp_picking:
                return
            anchor, swept = self._stamp_pick_anchor, self._stamp_pick_slot
            self._stamp_picking = False
            self._stamp_pick_anchor = self._stamp_pick_slot = None
            self._autoscroll_stop()
            self.update()
            if anchor is None:
                return
            # A drag that stayed inside one *cell* is a click: on a metatile map
            # the press and release slots can differ without the pointer ever
            # leaving the cell that both name.
            if swept is None or self._stamp_cell_of(swept) == self._stamp_cell_of(
                anchor
            ):
                self.stamp_pressed.emit(anchor, Qt.MouseButton.RightButton)
            else:
                self.stamp_area_picked.emit(anchor, swept)
            return
        if event.button() != Qt.MouseButton.LeftButton or not self._stamp_drag:
            return
        self._end_stamp_drag()
        self.stamp_finished.emit()

    def _stamp_pixel_press(self, event) -> None:  # noqa: ANN001 — Qt event
        """:meth:`_stamp_press` in image pixels.

        One difference from the slot gesture: a right press during a left drag
        **cancels** the drag rather than opening a pick, the rearrange drag's
        escape — a carried piece cannot be put down by a pick, and leaving it in
        the air while a band is swept would end in two answers on release.
        """
        button = event.button()
        if button == Qt.MouseButton.RightButton and self._stamp_drag:
            self._end_stamp_drag()
            self.stamp_pixel_cancelled.emit()
            self.update()
            return
        pixel = self._pixel_at(event.position())
        if pixel is None:
            return
        if button == Qt.MouseButton.LeftButton:
            self._stamp_drag = True
            self._stamp_pixel = pixel
            self.stamp_pixel_pressed.emit(pixel[0], pixel[1], button)
        elif button == Qt.MouseButton.RightButton:
            self._stamp_picking = True
            self._stamp_pick_from = self._stamp_pick_to = pixel
            self.update()

    def _stamp_pixel_move(self, event) -> None:  # noqa: ANN001 — Qt event
        buttons = event.buttons()
        if self._stamp_picking and buttons & Qt.MouseButton.RightButton:
            pixel = self._pixel_at(event.position(), clamp=True)
            if pixel is not None and pixel != self._stamp_pick_to:
                self._stamp_pick_to = pixel
                self.update()  # the band grows; nothing is reported until release
            return
        if self._stamp_drag and buttons & Qt.MouseButton.LeftButton:
            pixel = self._pixel_at(event.position(), clamp=True)
            if pixel is not None and pixel != self._stamp_pixel:
                self._stamp_pixel = pixel
                self.stamp_pixel_moved.emit(pixel[0], pixel[1])
            return
        if not buttons & (Qt.MouseButton.LeftButton | Qt.MouseButton.RightButton):
            self._report_stamp_pixel_hover(self._pixel_at(event.position()))

    def _stamp_pixel_release(self, event) -> None:  # noqa: ANN001 — Qt event
        if event.button() == Qt.MouseButton.RightButton:
            if not self._stamp_picking:
                return
            start, end = self._stamp_pick_from, self._stamp_pick_to
            self._end_stamp_pick()
            self.update()
            if start is None:
                return
            end = end or start
            # Click or band is asked in **tiles**, the slot gesture's rule in
            # the unit a sprite sheet is drawn in: a hand never releases on the
            # pixel it pressed, so asked per pixel every click would be a band.
            if self._pixel_tile(start) == self._pixel_tile(end):
                self.stamp_pixel_pressed.emit(
                    start[0], start[1], Qt.MouseButton.RightButton
                )
            else:
                self.stamp_pixel_area_picked.emit(
                    min(start[0], end[0]),
                    min(start[1], end[1]),
                    max(start[0], end[0]),
                    max(start[1], end[1]),
                )
            return
        if event.button() != Qt.MouseButton.LeftButton or not self._stamp_drag:
            return
        pixel = self._pixel_at(event.position(), clamp=True) or self._stamp_pixel
        self._end_stamp_drag()
        if pixel is not None:
            self.stamp_pixel_released.emit(pixel[0], pixel[1])

    def _pixel_tile(self, pixel: tuple[int, int]) -> tuple[int, int]:
        return pixel[0] // self._tile_w, pixel[1] // self._tile_h

    def _stamp_unit_tiles(self) -> tuple[int, int]:
        """The stamp gestures' unit in tiles — the stated one, or the block.

        The fallback is what makes :meth:`set_stamp_unit` optional: the
        arrangement's block is one cell on a tilemap (the window sets it so),
        and the cell is the placed unit everywhere a stamped chain has not said
        otherwise.
        """
        across, down = self._stamp_unit
        return across or max(1, self._block_cols), down or max(1, self._block_rows)

    def _stamp_cell_of(self, slot: int) -> tuple[int, int]:
        """Which placed **unit** ``slot`` is inside, in unit coordinates.

        A division of the slot's drawn position by :meth:`_stamp_unit_tiles`,
        which is all the canvas has to know about the format.
        """
        tile_x, tile_y = self._layout().slot_to_pos(slot)
        unit_w, unit_h = self._stamp_unit_tiles()
        return tile_x // unit_w, tile_y // unit_h

    def _pixel_press(self, event) -> None:  # noqa: ANN001 — Qt event
        """Begin a pixel gesture: report the pressed pixel and its button.

        A left press starts a drag (the pen/shape/marquee tools track it); a
        right press begins an eyedropper sweep the controller reads as sampling.
        A press outside the image is ignored, as the tile click always was.
        """
        pixel = self._pixel_at(event.position())
        if pixel is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._pixel_dragging = True
            self._last_pixel = pixel
        elif event.button() == Qt.MouseButton.RightButton:
            self._sampling = True
            self._last_sample = pixel
        self.pixel_pressed.emit(pixel[0], pixel[1], event.button())

    def _pixel_move(self, event) -> None:  # noqa: ANN001 — Qt event
        buttons = event.buttons()
        if self._pixel_dragging and buttons & Qt.MouseButton.LeftButton:
            pixel = self._pixel_at(event.position(), clamp=True)
            if pixel is not None and pixel != self._last_pixel:
                self._last_pixel = pixel
                self.pixel_moved.emit(pixel[0], pixel[1])
        elif self._sampling and buttons & Qt.MouseButton.RightButton:
            # Continuous eyedropper: re-emit a right press for each new pixel the
            # sweep reaches so the controller samples it. Not clamped — a sweep
            # off the image samples nothing rather than the edge color.
            pixel = self._pixel_at(event.position())
            if pixel is not None and pixel != self._last_sample:
                self._last_sample = pixel
                self.pixel_pressed.emit(pixel[0], pixel[1], Qt.MouseButton.RightButton)

    def _pixel_release(self, event) -> None:  # noqa: ANN001 — Qt event
        if event.button() == Qt.MouseButton.RightButton:
            self._sampling = False
            self._last_sample = None
            return
        if event.button() != Qt.MouseButton.LeftButton or not self._pixel_dragging:
            return
        self._pixel_dragging = False
        pixel = self._pixel_at(event.position(), clamp=True) or self._last_pixel
        self._last_pixel = None
        if pixel is not None:
            self.pixel_released.emit(pixel[0], pixel[1])

    def _update_size(self) -> None:
        self.setFixedSize(*self._scaled_size(self._image.width(), self._image.height()))
        self.update()

    def _slot_rect(self, tile_x: int, tile_y: int) -> QRect:
        """The widget-coord rect of one canvas slot."""
        return self._cell_rect(tile_x, tile_y, 1, 1)

    def _cell_rect(self, tile_x: int, tile_y: int, across: int, down: int) -> QRect:
        """The widget-coord rect of ``across`` x ``down`` slots at ``tile_x/y``.

        The one place a run of slots becomes a rectangle, so a wide run is scaled
        from its own far edge rather than from a scaled single cell multiplied up
        — under a fractional aspect the second drifts a pixel every few
        cells, and the labels, the backing and the line-end marks would each drift
        differently. Logical pixels, for hit-testing and repaint rectangles;
        what is *drawn* on a cell's edges is placed by :meth:`_device_cell_rect`.
        """
        return self._scaled_rect(
            tile_x * self._tile_w,
            tile_y * self._tile_h,
            across * self._tile_w,
            down * self._tile_h,
        )

    def _device_cell_rect(
        self, tile_x: int, tile_y: int, across: int, down: int
    ) -> QRect:
        """:meth:`_cell_rect` in physical pixels — on the art's own edges at any
        screen scale (:meth:`~celpix.ui.panzoom.PanZoomSurface._device_rect`)."""
        return self._device_rect(
            tile_x * self._tile_w,
            tile_y * self._tile_h,
            across * self._tile_w,
            down * self._tile_h,
        )

    def _logical_rect(self, device: QRect) -> QRectF:
        """A physical-pixel rectangle back in the logical pixels text is laid
        out in: a label drawn there sits on its cell's real edges, at the font
        size it would have anywhere else."""
        ratio = self._ratio()
        return QRectF(
            device.x() / ratio,
            device.y() / ratio,
            device.width() / ratio,
            device.height() / ratio,
        )

    def _background_region(self) -> QRegion | None:
        """Region of cells that are backing, not data, in physical pixels — or
        None.

        Cells past the filled tile count (a partial last window) — and, under a
        block layout, any block-grid gap cell that holds no tile — are painted as
        the neutral surround so nothing implies a tile is there. Plain row-major
        keeps the fast path: the padding is one contiguous tail of the last data
        row (tiles are a linear stream).

        Physical pixels because the art's edges are: on a scaled screen a region
        rounded to logical pixels starts up to a physical pixel off the last tile,
        and either hides a column of it or shows one inside the backing.

        **Kept until what it is derived from moves.** Every paint asks, and under
        a block layout the answer walks every cell of the window — milliseconds
        on a large map, paid again by each hover repaint of a pen preview. The
        key is the whole of the input, so no setter has to remember to drop it.
        """
        if self._filled_tiles is None or self._image.isNull():
            return None
        key = (
            self._filled_tiles,
            self._image.width(),
            self._image.height(),
            self._tile_w,
            self._tile_h,
            self._block_cols,
            self._block_rows,
            self._block_order,
            self._physical_zoom(),
        )
        memo = self._background_memo
        if memo is None or memo[0] != key:
            memo = self._background_memo = (key, self._derive_background_region())
        return memo[1]

    def _derive_background_region(self) -> QRegion | None:
        """:meth:`_background_region`, worked out from scratch."""
        layout = self._layout()
        cols, rows = self._columns(), self._rows()
        if layout.is_plain:
            remainder = self._filled_tiles % cols
            row = self._filled_tiles // cols
            if remainder == 0 or row >= rows:
                return None
            return QRegion(self._device_cell_rect(remainder, row, cols - remainder, 1))
        # Backing cells are unioned a horizontal *run* at a time rather than one
        # by one: a region union costs the same for a wide rect as a narrow one,
        # and a window can hold thousands of cells.
        region = QRegion()
        filled = self._filled_tiles
        for tile_y in range(rows):
            start = None
            for tile_x in range(cols + 1):  # one past the end flushes the last run
                slot = None if tile_x == cols else layout.pos_to_slot(tile_x, tile_y)
                backing = tile_x < cols and (slot is None or slot >= filled)
                if backing:
                    if start is None:
                        start = tile_x
                    continue
                if start is not None:
                    run = self._device_cell_rect(start, tile_y, tile_x - start, 1)
                    region = region.united(QRegion(run))
                    start = None
        return region if not region.isEmpty() else None

    def paintEvent(self, event) -> None:  # noqa: ANN001 — Qt override
        if self._image.isNull():
            return
        # Everything below is confined to the exposed rect. Qt clips to it anyway,
        # but the overlays are drawn per line / per cell — issuing the ones that
        # fall outside costs as much as the ones that don't, and a scrolled view
        # exposes a sliver of a canvas that can be thousands of pixels across.
        exposed = event.rect()
        painter = QPainter(self)
        # Nearest-neighbour: pixels must stay crisp when magnified.
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        zx, zy = self._zoom_x, self._zoom_y
        # Laid down under everything, so the canvas never shows whatever the
        # widget was last painted with. Past-end slots keep this plain gray;
        # the picture's own rect gets the checkerboard just below.
        painter.fillRect(exposed, CANVAS_BACKGROUND)
        # Past-end slots in a partial last row are backing, not data: clip them
        # out of everything drawn below so nothing (not even a grid line)
        # suggests a tile is there. The region is in physical pixels, so it is
        # set with the screen's scale undone; a clip is held in device pixels
        # once set, so it stays put under the scale the art is drawn with.
        background = self._background_region()
        if background is not None:
            ratio = self._ratio()
            whole = QRect(
                0,
                0,
                math.ceil(self.width() * ratio),
                math.ceil(self.height() * ratio),
            )
            painter.scale(1 / ratio, 1 / ratio)
            painter.setClipRegion(QRegion(whole).subtracted(background))
            painter.resetTransform()
        painter.scale(zx, zy)
        # Under the image and inside the past-end clip, in the picture's own
        # pixels, so the brush's texture scales with the zoom as the art does.
        # Only a clear pixel lets it through (:func:`clear_brush`).
        painter.fillRect(
            QRect(0, 0, self._image.width(), self._image.height()), clear_brush()
        )
        painter.drawImage(0, 0, self._image)

        painter.resetTransform()
        # The grid is a viewing aid, not part of the art: drawn in screen pixels
        # (after resetTransform) so its lines stay 1px crisp at any zoom, and only
        # once a tile is at least 2px *each way* so it never swamps the pixels
        # themselves. The narrower axis decides, since it is the one that would be
        # swamped — under a 1:2 pixel at the reducing level the wide axis is
        # comfortably clear of it and the tall one is not.
        if (
            self._show_grid
            and self._grid_style is not GridStyle.NONE
            and min(zx, zy) >= 2
        ):
            self._draw_grid(painter, zx, zy, exposed)
        # On the lattice and under every outline: an origin is structure, read
        # beside the grid lines, and a pick ring over it must stay whole. On its
        # own switch, not the grid's (:meth:`set_origin_marks`).
        self._paint_origin_marks(painter, exposed)
        # Over the lattice and under the labels: it is read as structure, and a
        # cell that carries both a number and a line end must not hide either.
        self._paint_line_ends(painter, exposed)
        self._paint_palette_rows(painter, exposed)
        self._paint_tile_ids(painter, exposed)
        self._paint_cell_attrs(painter, exposed)
        self._paint_selection(painter, exposed)
        self._paint_overlays(painter, exposed)
        painter.end()

    def _paint_overlays(self, painter: QPainter, exposed: QRect) -> None:
        """Draw the float, and whatever else the armed interaction wants.

        The float goes down first (a lifted image the user is dragging), then its
        outline. Both pixel editing and the rearrange tool put something in the
        air, so the float is painted for either; the marquee and pen preview
        belong to pixel editing alone, the drop target to the rearrange, and the
        stamp tool's pair — the held tiles over the hovered cell, the pick drag's
        rectangle — to that tool's own armed flag, with the float and the
        pixel-space drop boxes beside them where the stamp reports pixels
        (pieces carried over a sprite map, :meth:`set_stamp_in_pixels`).

        Gated on the mode rather than trusting the overlays to be ``None`` there:
        undo steps through pixel-mode selections wherever the history is walked,
        tile mode included, and it restores them by driving these same setters. A
        pixel rectangle drawn over the tile view is then a stray outline the user
        has no way to explain or dismiss.

        The **pick outline** is the exception, and ungated for the reason the
        others are gated: nothing but the window sets it, it is cleared the moment
        what is on screen stops being a sprite object, and it says which subsprite
        is selected — which is as true while its pixels are being edited as while
        they are being looked at.
        """
        with self._device_pixels(painter):
            self._paint_device_overlays(painter, self._device_area(exposed))

    def _paint_device_overlays(self, painter: QPainter, area: QRect) -> None:
        """:meth:`_paint_overlays` in physical pixels, ``area`` the exposed band
        — each mark on the art's own edges at any screen scale."""
        ring = self._device_width(1)
        for outline in self._pick_outline or ():
            paint_selection_outline(
                painter,
                self._device_rect(*outline.getRect()),
                color=GRID_STRUCTURE_COLOR,
                width=ring,
            )
        if self._stamping:
            if self._stamp_in_pixels:
                # Pieces carried over a sprite map: the rearrange drag's pair,
                # the drop boxes under the float, on the stamp tool's flag.
                self._paint_drop_rects(painter, area)
                self._paint_float(painter, ring)
            self._paint_stamp_pick(painter, ring)
            self._paint_stamp_preview(painter, ring)
            return
        pixel_mode = self._edit_mode is EditMode.PIXEL
        if not (pixel_mode or self._rearranging):
            return
        if self._rearranging:
            self._paint_drop_target(painter, area)
            self._paint_drop_rects(painter, area)
        self._paint_float(painter, ring)
        if not pixel_mode:
            return
        if self._marquee is not None and not self._marquee.isNull():
            paint_selection_outline(
                painter, self._device_rect(*self._marquee.getRect()), width=ring
            )
        self._paint_pen_preview(painter, ring)

    def _paint_float(self, painter: QPainter, ring: int) -> None:
        """The lifted image at its float position, and its outline."""
        if self._float_image is None:
            return
        fx, fy = self._float_pos
        rect = self._device_rect(
            fx, fy, self._float_image.width(), self._float_image.height()
        )
        painter.drawImage(rect, self._float_image)
        paint_selection_outline(painter, rect, width=ring)

    def _paint_origin_marks(self, painter: QPainter, exposed: QRect) -> None:
        """The two axis lines through each object origin, across its frame
        (:meth:`set_origin_marks`).

        Through the origin pixel's top-left **corner**, which is the point an
        offset of (0, 0) puts a piece's corner on, one screen pixel thick so
        they read the same at every zoom. Filled rects rather than lines: a
        one-pixel aliased line lands on either side of its path by rounding,
        and the two have to cross exactly on the corner. Each line is drawn
        only where its axis actually crosses the frame: under a fitted box an
        object drawn wholly to one side of its origin leaves the origin outside
        the frame, and a line through it there would cut across a neighbour.
        """
        if not self._origin_marks or self._origin_extent is None:
            return
        left, top, width, height = self._origin_extent
        with self._device_pixels(painter):
            area = self._device_area(exposed)
            thick = self._device_width(1)
            for x, y in self._origin_marks:
                corner = self._device_rect(x, y, 0, 0)
                span = self._device_rect(x + left, y + top, width, height)
                cx, cy = corner.x(), corner.y()
                if span.top() <= cy < span.top() + span.height():
                    horizontal = QRect(span.x(), cy, span.width(), thick)
                    if horizontal.intersects(area):
                        painter.fillRect(horizontal, GRID_STRUCTURE_COLOR)
                if span.left() <= cx < span.left() + span.width():
                    vertical = QRect(cx, span.y(), thick, span.height())
                    if vertical.intersects(area):
                        painter.fillRect(vertical, GRID_STRUCTURE_COLOR)

    def _paint_drop_rects(self, painter: QPainter, area: QRect) -> None:
        """Outline the pixel-space drop boxes (:meth:`set_drop_rects`), in the
        drop target's band and colours."""
        if not self._drop_rects:
            return
        color = DROP_TARGET_COLOR if self._drop_rects_valid else DROP_REFUSED_COLOR
        width = self._device_width(DROP_TARGET_WIDTH)
        painter.setPen(QPen(color, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for rect in self._drop_rects:
            box = self._device_rect(*rect.getRect())
            if box.intersects(area):
                _paint_band(painter, box, width)

    def _paint_drop_target(self, painter: QPainter, area: QRect) -> None:
        """Outline the cells a rearrange drag would land on (physical pixels,
        ``area`` the exposed band).

        Under the float, so the tile being carried stays readable over its
        destination. The invalid color is the only place the canvas says *no* to
        a gesture, and it has to read as a refusal at a glance — the swap would
        otherwise look like it simply didn't take.
        """
        if not self._drop_slots:
            return
        layout = self._layout()
        color = DROP_TARGET_COLOR if self._drop_valid else DROP_REFUSED_COLOR
        width = self._device_width(DROP_TARGET_WIDTH)
        painter.setPen(QPen(color, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cols, rows = self._columns(), self._rows()
        for slot in self._drop_slots:
            tile_x, tile_y = layout.slot_to_pos(slot)
            if 0 <= tile_x < cols and 0 <= tile_y < rows:
                cell = self._device_cell_rect(tile_x, tile_y, 1, 1)
                if cell.intersects(area):
                    _paint_band(painter, cell, width)

    def _paint_pen_preview(self, painter: QPainter, ring: int) -> None:
        """Tint the pixel the pen is aimed at, in the colour it would write.

        Drawn last so it sits above the art and the selection overlays, and while
        panning it is suppressed — the hand is moving the view, not painting. The
        pen colour can be indistinguishable from what is already there, so a thin
        contrasting outline keeps the target visible either way.
        """
        if self._preview_color is None or self._hover_pixel is None or self._panning:
            return
        x, y = self._hover_pixel
        rect = self._device_rect(x, y, 1, 1)
        # At the reducing level a pixel is half a screen pixel; the preview still
        # has to mark *something*, so neither side shrinks below one.
        rect.setWidth(max(1, rect.width()))
        rect.setHeight(max(1, rect.height()))
        painter.fillRect(rect, self._preview_color)
        _preview_outline(painter, rect, ring)

    def _paint_stamp_preview(self, painter: QPainter, ring: int) -> None:
        """The held tiles over the cell they would land on — the pen preview at
        cell scale.

        Anchored on the hovered **unit**'s own corner, so what is shown is where
        a press would put it: the unit under the pointer — a cell, or a stamped
        chain's whole stamp (:meth:`_stamp_unit_tiles`) — takes the picture's
        top-left and the rest extends right and down, clipped by the widget
        exactly as the landing is clipped by the map. Suppressed while panning
        (the hand is moving the view) and while a pick drag is choosing a new
        stamp — previewing the old one under the rectangle being picked would
        show two different answers to "what is held".
        """
        if (
            self._stamp_preview is None
            or self._hover_pixel is None
            or self._panning
            or self._stamp_picking
        ):
            return
        if self._stamp_preview_at is not None:
            # Placed by the controller, which alone knows how the landing snaps
            # — still shown only while the pointer is over the canvas, as the
            # anchored ghost is.
            x, y = self._stamp_preview_at
        else:
            x, y = self._hover_pixel
            unit_w, unit_h = self._stamp_unit_tiles()
            cell_w = self._tile_w * unit_w
            cell_h = self._tile_h * unit_h
            x, y = x // cell_w * cell_w, y // cell_h * cell_h
        rect = self._device_rect(
            x, y, self._stamp_preview.width(), self._stamp_preview.height()
        )
        painter.drawImage(rect, self._stamp_preview)
        _preview_outline(painter, rect, ring)

    def _paint_stamp_pick(self, painter: QPainter, ring: int) -> None:
        """Outline the cells a right drag has swept so far.

        The selection outline's own language, because that is what the gesture
        is making: the rectangle that will be held when the button comes up.
        Snapped to whole units for the reason the pick itself is — a stamp lays
        whole units (a cell, or a stamped chain's whole stamp), so a rectangle
        cutting one in half would promise a pick the release cannot deliver.

        In pixels where the gestures are (:meth:`set_stamp_in_pixels`): the band
        a release would report, pixel for pixel, since what it picks are pieces
        and not units.
        """
        if not self._stamp_picking:
            return
        if self._stamp_in_pixels:
            start, end = self._stamp_pick_from, self._stamp_pick_to
            if start is None:
                return
            end = end or start
            x0, x1 = min(start[0], end[0]), max(start[0], end[0])
            y0, y1 = min(start[1], end[1]), max(start[1], end[1])
            rect = self._device_rect(x0, y0, x1 - x0 + 1, y1 - y0 + 1)
            paint_selection_outline(painter, rect, width=ring)
            return
        if self._stamp_pick_anchor is None:
            return
        swept = self._stamp_pick_slot
        ax, ay = self._stamp_cell_of(self._stamp_pick_anchor)
        bx, by = self._stamp_cell_of(
            self._stamp_pick_anchor if swept is None else swept
        )
        x0, x1 = min(ax, bx), max(ax, bx)
        y0, y1 = min(ay, by), max(ay, by)
        across, down = self._stamp_unit_tiles()
        rect = self._device_cell_rect(
            x0 * across, y0 * down, (x1 - x0 + 1) * across, (y1 - y0 + 1) * down
        )
        paint_selection_outline(painter, rect, width=ring)

    def _grid_levels(
        self, zx: float, zy: float
    ) -> list[tuple[tuple[int, int], QColor]]:
        """The lattice at this scale: each level's step, in **image pixels**, and
        the color to stroke it in — fine level first, empty when nothing is drawn.

        What each level counts is the mode's whole job
        (:class:`~celpix.core.document.GridMode`), and the two questions are
        independent. The **fine** (grey) level is the unit being worked in — a
        pixel in pixel mode, a tile in tile mode. The **structural** (blue) level
        is what that unit sits inside: the arrangement's **block** whenever
        ``block_grid`` is on, and otherwise the step that reads as structure
        without one — the tile in pixel mode, the 8-tile square in tile mode.
        Everything below works from this list alone, so neither the drawing nor
        the cached cell has to know which mode produced it.

        Each level's opacity follows its cell size (:data:`GRID_FADE_PX`), and a
        level faded past :data:`GRID_MIN_ALPHA` is dropped rather than drawn as a
        smudge — which is how the pixel level bows out as the view zooms away
        from it, leaving its coarse level holding the lattice alone. Whether the
        grid is shown at all is the caller's question, not this one's.
        """
        tile = (self._tile_w, self._tile_h)
        if self._grid_mode is GridMode.PIXEL:
            fine = (1, 1)
            # On the zoom rather than the cell size, since for a one-pixel cell
            # they are the same number and the zoom curve is the gentler of the
            # two — the pixel level is the one being zoomed *in* to see. The
            # narrower axis, for the reason the grid's own gate takes it: that is
            # the direction the lattice crowds the art in.
            zoom = min(zx, zy)
            fine_alpha = int(GRID_ALPHA * (zoom - 2) // (GRID_PIXEL_FULL_ZOOM - 2))
            unblocked = tile
        else:
            fine = tile
            fine_alpha = self._faded(fine, zx, zy, GRID_ALPHA)
            unblocked = (tile[0] * GRID_COARSE_TILES, tile[1] * GRID_COARSE_TILES)
        # A block grid on the default 1×1 arrangement lands the structural step on
        # every tile — right, if degenerate: there every tile *is* a block.
        coarse = (
            (tile[0] * self._block_cols, tile[1] * self._block_rows)
            if self._block_grid
            else unblocked
        )
        levels = [
            (fine, _tinted(GRID_FINE_COLOR, min(GRID_ALPHA, fine_alpha))),
            (
                coarse,
                _tinted(
                    GRID_STRUCTURE_COLOR, self._faded(coarse, zx, zy, GRID_COARSE_ALPHA)
                ),
            ),
        ]
        return [
            (step, color) for step, color in levels if color.alpha() > GRID_MIN_ALPHA
        ]

    @staticmethod
    def _faded(step: tuple[int, int], zx: float, zy: float, full: int) -> int:
        """``full`` opacity, scaled down while ``step``'s cell is small on screen.

        The mean of the cell's two sides *as drawn*, which is what makes a
        non-square pixel fade on what is actually on screen rather than on what
        the image measures: a 16x8 tile under a 1:2 pixel is a 16x16 square there,
        and fading it as though it were half as tall would drop the tile lattice
        off a view it comfortably fits.
        """
        cell = (step[0] * zx + step[1] * zy) / 2
        return min(full, int(full * cell / GRID_FADE_PX))

    def _draw_grid(
        self, painter: QPainter, zx: float, zy: float, exposed: QRect
    ) -> None:
        """Draw the two-level grid in the current style.

        POINT dots the finest level's corners in the fine color; the line
        styles draw the fine grid (grey) with the structural one (blue) laid over
        it, so the bigger boundaries stand out from the lattice between them.

        Both are one repeating cell, so the whole lattice is a tiled blit of that
        cell (:data:`GRID_PATTERN_MAX`) — falling back to stroking the lines when
        the cell is too big to be worth holding, which is also when there are few
        enough of them for it not to matter.

        **Drawn in physical pixels.** The art lands each image pixel on a whole
        number of physical pixels (:meth:`~celpix.ui.panzoom.PanZoomSurface.
        _physical_zoom`), which on a screen scaled to 125% or 150% is not a whole
        number of logical ones — a lattice placed in logical pixels would fall
        between the art's edges, and a one-wide line would land one or two
        physical pixels wide by where it fell. Undoing the screen's scale puts
        every position and every line width below in physical pixels. ``zx`` and
        ``zy`` stay logical: they say how big a cell *looks*, which is what the
        levels fade on.
        """
        levels = self._grid_levels(zx, zy)
        if not levels:
            return
        px, py = self._physical_zoom()
        with self._device_pixels(painter):
            self._draw_physical_grid(
                painter, px, py, self._device_area(exposed), levels
            )

    def _draw_physical_grid(
        self,
        painter: QPainter,
        zx: float,
        zy: float,
        exposed: QRect,
        levels: list[tuple[tuple[int, int], QColor]],
    ) -> None:
        """:meth:`_draw_grid` with everything in physical pixels: ``zx``/``zy``
        image pixels to physical, ``exposed`` the band to cover."""
        pattern = self._grid_pattern_for(zx, zy, levels)
        if pattern is not None:
            self._tile_grid(painter, pattern, exposed)
            return
        img_w, img_h = self._image.width(), self._image.height()
        # Clamp the lines to the exposed band and skip the ones outside it: the
        # lattice spans the whole canvas, which is mostly off screen.
        top, bottom = exposed.top(), exposed.bottom()
        left, right = exposed.left(), exposed.right()
        if self._grid_style is GridStyle.POINT:
            step_x, step_y = levels[0][0]
            # Always the fine color, at full strength: dots mark one level only,
            # so there is no second one for the structural color to distinguish
            # them from — and one pixel of a faded color is nothing at all.
            painter.setPen(_tinted(GRID_FINE_COLOR, GRID_COARSE_ALPHA))
            for gx in range(step_x, img_w, step_x):
                at_x = math.floor(gx * zx + 0.5)
                if not left <= at_x <= right:
                    continue
                for gy in range(step_y, img_h, step_y):
                    at_y = math.floor(gy * zy + 0.5)
                    if top <= at_y <= bottom:
                        painter.drawPoint(at_x, at_y)
            return
        pen_style = _GRID_PEN_STYLES[self._grid_style]
        # Fine first, then coarse over it: shared boundaries read as coarse.
        for (step_x, step_y), color in levels:
            pen = QPen(color)
            pen.setStyle(pen_style)
            painter.setPen(pen)
            # Half up, as the blit rounds the art's own pixel edges.
            for gx in range(step_x, img_w, step_x):
                at_x = math.floor(gx * zx + 0.5)
                if left <= at_x <= right:
                    painter.drawLine(at_x, top, at_x, bottom)
            for gy in range(step_y, img_h, step_y):
                at_y = math.floor(gy * zy + 0.5)
                if top <= at_y <= bottom:
                    painter.drawLine(left, at_y, right, at_y)

    def _tile_grid(
        self, painter: QPainter, pattern: _GridPattern, exposed: QRect
    ) -> None:
        """Repeat the lattice cell over the exposed area, anchored on the canvas.

        The tiled area starts one pixel in from the top-left, since the cell's own
        origin is a coarse boundary and the image's border is not; the two edge
        strips put back the line pixels that leaves out. Every offset is taken
        modulo the period against the *canvas* origin, so what lands where does
        not depend on which band of the canvas happens to be exposed.
        """
        cell = pattern.pixmap
        width, height = cell.width(), cell.height()
        # The art's own extent rather than the widget's: on a scaled screen the
        # widget is rounded up to whole logical pixels and can run a physical
        # pixel past the last image pixel.
        px, py = self._physical_zoom()
        span_w = math.floor(self._image.width() * px + 0.5)
        span_h = math.floor(self._image.height() * py + 0.5)
        target = exposed.intersected(
            QRect(1, 1, max(0, span_w - 1), max(0, span_h - 1))
        )
        if not target.isEmpty():
            painter.drawTiledPixmap(
                target, cell, QPoint(target.x() % width, target.y() % height)
            )
        if pattern.top is not None and exposed.top() == 0 and exposed.width() > 1:
            strip = QRect(max(1, exposed.left()), 0, 0, 1)
            strip.setRight(exposed.right())
            painter.drawTiledPixmap(strip, pattern.top, QPoint(strip.x() % width, 0))
        if pattern.left is not None and exposed.left() == 0 and exposed.height() > 1:
            strip = QRect(0, max(1, exposed.top()), 1, 0)
            strip.setBottom(exposed.bottom())
            painter.drawTiledPixmap(strip, pattern.left, QPoint(0, strip.y() % height))

    def _grid_pattern_for(
        self, zx: float, zy: float, levels: list[tuple[tuple[int, int], QColor]]
    ) -> _GridPattern | None:
        """The cached lattice cell for the current style/scale/mode/steps.

        ``zx``/``zy`` are image pixels to *physical* pixels (:meth:`_draw_grid`),
        so the cell is built pixel for pixel at the screen's own resolution.

        ``None`` when one period is larger than :data:`GRID_PATTERN_MAX` a side,
        which sends :meth:`_draw_grid` down the line-stroking path instead — the
        block grid on a tall block is the usual way there.

        And ``None`` for a **fractional** scale, which only a non-square pixel
        whose sides are not multiples of each other produces (8:7 and its like).
        A repeating cell can only express a lattice with a whole-pixel period;
        there the lines land on an uneven grid, one rounded position at a time,
        and there is no cell to repeat. The stroking path draws exactly that and
        is what the fall-through reaches.
        """
        if not levels:
            return None
        if zx != int(zx) or zy != int(zy):
            return None
        zx, zy = int(zx), int(zy)
        style = self._grid_style
        # POINT's period is the level it dots — it marks corners, with no second
        # level; the line styles repeat over one coarse cell.
        period = levels[0][0] if style is GridStyle.POINT else levels[-1][0]
        width, height = period[0] * zx, period[1] * zy
        if width > GRID_PATTERN_MAX or height > GRID_PATTERN_MAX:
            return None
        # The colors are part of what shapes the cell, not just the steps: both
        # fade with the zoom, so the same lattice at two zooms is two cells.
        key = (style, zx, zy, tuple((step, color.rgba()) for step, color in levels))
        cached = self._grid_pattern
        if cached is not None and cached.key == key:
            return cached
        if style is GridStyle.POINT:
            # Corner dots never fall on the image's first row or column, so this
            # style needs no edge strips.
            pattern = _GridPattern(
                key, self._grid_square(zx, zy, width, height, levels)
            )
        else:
            pattern = _GridPattern(
                key,
                self._grid_square(zx, zy, width, height, levels),
                self._grid_square(zx, zy, width, height, levels, only="vertical").copy(
                    0, 0, width, 1
                ),
                self._grid_square(
                    zx, zy, width, height, levels, only="horizontal"
                ).copy(0, 0, 1, height),
            )
        self._grid_pattern = pattern
        return pattern

    def _grid_square(
        self,
        zx: int,
        zy: int,
        width: int,
        height: int,
        levels: list[tuple[tuple[int, int], QColor]],
        only: str | None = None,
    ) -> QPixmap:
        """Draw one period of the lattice into a transparent pixmap.

        ``only`` keeps just the vertical or just the horizontal lines, which is
        what the two edge strips are cut from: canvas row 0 shows the verticals
        crossing it and nothing else, and column 0 the horizontals.
        """
        pixmap = QPixmap(width, height)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        if self._grid_style is GridStyle.POINT:
            painter.setPen(_tinted(GRID_FINE_COLOR, GRID_COARSE_ALPHA))
            painter.drawPoint(0, 0)
            painter.end()
            return pixmap
        pen_style = _GRID_PEN_STYLES[self._grid_style]
        # The square's own origin is the coarse boundary; the steps inside it are
        # the fine ones. Fine first, so a crossing reads coarse — and from 0 rather
        # than the first step inside, because a coarse boundary is a fine boundary
        # too and the fine line under it is what gives the coarse line its
        # brightness. The last level *is* the square, so it needs only its origin
        # line.
        drawn = [
            (color, (range(0, width, step[0] * zx), range(0, height, step[1] * zy)))
            for step, color in levels[:-1]
        ]
        drawn.append((levels[-1][1], (range(1), range(1))))
        for color, positions in drawn:
            pen = QPen(color)
            pen.setStyle(pen_style)
            painter.setPen(pen)
            if only != "horizontal":
                for gx in positions[0]:
                    painter.drawLine(gx, 0, gx, height)
            if only != "vertical":
                for gy in positions[1]:
                    painter.drawLine(0, gy, width, gy)
        painter.end()
        return pixmap

    def _exposed_cells(
        self,
        exposed: QRect,
        values: Sequence[object],
        across: int,
        down: int,
        *,
        keep: Callable[[object], bool] = lambda value: value is not None,
    ) -> Iterator[tuple[int, object, QRect]]:
        """``(slot, value, rect)`` for each labelled cell ``exposed`` touches,
        ``rect`` in physical pixels (:meth:`_device_cell_rect`).

        The walk every per-cell overlay shares: ``values`` is per slot, a cell
        is ``across`` x ``down`` slots, and ``keep`` says which values are worth
        a mark. Bounded by the exposed band of slots (:meth:`_exposed_slots`)
        and then by its columns — a slot band is whole rows of the window, which
        can be hundreds of tiles across where the exposed strip is twenty. Both
        are read off the same rectangle the drawing is clipped to, so what they
        take out is only ever what would have been clipped away. The columns
        reach one cell further left, since a mark is written from its cell's
        left edge and the cell before the strip may start outside it.
        """
        layout = self._layout()
        cols, canvas_rows = self._columns(), self._rows()
        band = self._exposed_slots(exposed)
        left, right = self._exposed_columns(exposed, self._tile_w)
        left, right = max(0, left - across), min(cols, right)
        area = self._device_area(exposed)
        for slot in range(band.start, min(band.stop, len(values))):
            value = values[slot]
            if not keep(value):
                continue
            tile_x, tile_y = layout.slot_to_pos(slot)
            if not (left <= tile_x < right and 0 <= tile_y < canvas_rows):
                continue
            rect = self._device_cell_rect(tile_x, tile_y, across, down)
            if area.intersects(rect):
                yield slot, value, rect

    @staticmethod
    def _label_font(painter: QPainter, cell_h: float) -> None:
        """The overlays' label face: bold, a third of the cell, in the grid ink.

        Floored where a digit still reads and capped where it stops needing to
        grow; in the grid's own colour because a label is the same kind of thing
        — an annotation laid over the art, one the eye can ignore.
        """
        font = painter.font()
        font.setPixelSize(max(_ROW_LABEL_MIN - 2, min(int(cell_h // 3), 14)))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(_tinted(GRID_FINE_COLOR, GRID_COARSE_ALPHA))

    def _paint_palette_rows(self, painter: QPainter, exposed: QRect) -> None:
        """Number each labelled tile with its palette row, bottom-left corner.

        In the grid's own colour, because it is the same kind of thing: an
        annotation laid over the art rather than part of it, and one the eye
        should be able to ignore. Skipped entirely below a zoom where a digit
        would not fit inside a tile — a number spilling across its neighbours
        would say less than nothing.

        The **bottom** left, because the two overlays can now be on together: a
        tilemap's cells name both a tile and a row, so the id keeps the top-left
        corner it has always had and the row sits under it. Per *tile* rather
        than per cell (:meth:`_paint_tile_ids` widens to the cell): the labels
        arrive per slot on a pixel document, where a block arrangement would
        otherwise stack a block's worth of numbers in one place.
        """
        rows = self._palette_rows
        if not rows:
            return
        cell_w = self._tile_w * self._zoom_x
        cell_h = self._tile_h * self._zoom_y
        if cell_w < _ROW_LABEL_MIN or cell_h < _ROW_LABEL_MIN:
            return
        self._label_font(painter, cell_h)
        # ``row`` 0 named is still a row; only a slot naming none is skipped.
        for _slot, row, rect in self._exposed_cells(exposed, rows, 1, 1):
            painter.drawText(
                self._logical_rect(rect).adjusted(1, 0, 0, 0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
                str(row),
            )

    def _paint_tile_ids(self, painter: QPainter, exposed: QRect) -> None:
        """Number each tilemap cell with the tile it names, top-left corner.

        The palette-row overlay's twin, in the same colour and the corner above
        it: a tilemap cell names a tile *and* a row, so the two can be on
        together and the id keeps the top-left it has always had.

        Two differences the number itself forces. It is drawn into the whole
        **cell** rather than one tile, because a metatile's label would not fit
        inside its top-left eighth; and the fit is tested against the widest label
        actually present rather than a fixed minimum, since ``$3FF`` needs four
        times the room a palette row's single digit does. That widest label is
        measured when the list arrives (:meth:`set_tile_ids`) and the fit tested
        once here — both off the per-cell path, which a screen of thousands of
        cells would otherwise show.

        Hex with the ``$`` the Base tile spin uses: a bare ``10`` over a tile
        cannot say whether it means sixteen, and this is the number you carry to
        that spin, a hex editor or a bank listing.
        """
        ids = self._tile_ids
        if not ids:
            return
        across, down = max(1, self._block_cols), max(1, self._block_rows)
        cell_w = self._tile_w * self._zoom_x * across
        cell_h = self._tile_h * self._zoom_y * down
        if cell_h < _ROW_LABEL_MIN:
            return
        self._label_font(painter, cell_h)
        metrics = painter.fontMetrics()
        if metrics.horizontalAdvance(_tile_id_text(self._widest_tile_id)) + 2 > cell_w:
            return
        for _slot, value, rect in self._exposed_cells(exposed, ids, across, down):
            painter.drawText(
                self._logical_rect(rect).adjusted(1, 0, 0, 0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                _tile_id_text(value),
            )

    def _paint_cell_attrs(self, painter: QPainter, exposed: QRect) -> None:
        """Badge the cells whose invisible attributes are set — right corners.

        The right-hand corners because the labels own the left ones: the tile
        id keeps the top-left and the palette row the bottom-left, so a cell
        can show all four without collision. Priority is the **top**-right,
        filled — the field artists actually paint; flags the bottom-right,
        hollow — a marker that bits celPix does not model are riding along.
        Each badge sits in a near-black frame, which is what keeps it
        separable from art of any colour.

        Skipped whole below :data:`ATTR_BADGE_MIN_CELL` — the fits-or-skip rule
        the tile-id overlay follows, and at that size a badge would be most of
        the tile it annotates.
        """
        marks = self._cell_attrs
        if not marks:
            return
        across, down = max(1, self._block_cols), max(1, self._block_rows)
        cell_w = self._tile_w * self._zoom_x * across
        cell_h = self._tile_h * self._zoom_y * down
        if min(cell_w, cell_h) < ATTR_BADGE_MIN_CELL:
            return
        side = max(4, min(int(cell_h // 4), 10))
        cells = self._exposed_cells(exposed, marks, across, down, keep=bool)
        with self._device_pixels(painter):
            # Sized in physical pixels, so a badge keeps its size on a scaled
            # screen while its corner sits on the cell's real one.
            side = self._device_width(side)
            inset = self._device_width(1)
            # A mask of 0 is no attribute set, so nothing to badge.
            for _slot, mask, cell in cells:
                corner_x = cell.right() - side
                if mask & ATTR_PRIORITY_BIT:
                    badge = QRect(corner_x, cell.y() + inset, side, side)
                    painter.fillRect(badge, ATTR_PRIORITY_COLOR)
                    painter.setPen(ATTR_BADGE_FRAME)
                    painter.drawRect(badge)
                if mask & ATTR_FLAGS_BIT:
                    badge = QRect(corner_x, cell.bottom() - side, side, side)
                    painter.setPen(ATTR_BADGE_FRAME)
                    painter.drawRect(badge)
                    painter.setPen(ATTR_FLAGS_COLOR)
                    painter.drawRect(badge.adjusted(inset, inset, -inset, -inset))

    def _paint_line_ends(self, painter: QPainter, exposed: QRect) -> None:
        """Rule the trailing edge of every cell a fontmap's line ends on.

        Inside the cell rather than on the boundary between it and the next, for
        two reasons that point the same way. A line that ends in the **last
        column** — which is every line of a fixed-width message box — would
        otherwise fall on the canvas's own edge and be half of it or none of it;
        and the mark belongs to *that* cell, since it is that character carrying
        the terminator bit or being the break code. Drawn inside, it reads as the
        stop it is and is always fully on screen.

        Filled rather than stroked: a rectangle blits, where a translucent
        one-pixel line is the slow path Qt's raster engine takes
        (:data:`GRID_PATTERN_MAX`'s comment) — and a text region is thousands of
        cells with a mark on every eighteenth.
        """
        if not self._line_ends:
            return
        across, down = max(1, self._block_cols), max(1, self._block_rows)
        cell_w = self._tile_w * self._zoom_x * across
        width = self._device_width(LINE_END_WIDTH if cell_w >= LINE_END_MIN_CELL else 1)
        area = self._device_area(exposed)
        layout = self._layout()
        cols, rows = self._columns(), self._rows()
        # Walked as the *set* rather than as the band, this one being sparse — a
        # mark every line rather than one per cell. The band is what it is tested
        # against, which is a lookup where a rectangle per mark was not.
        band = self._exposed_slots(exposed)
        with self._device_pixels(painter):
            for slot in self._line_ends:
                if slot not in band:
                    continue
                tile_x, tile_y = layout.slot_to_pos(slot)
                if not (0 <= tile_x < cols and 0 <= tile_y < rows):
                    continue
                cell = self._device_cell_rect(tile_x, tile_y, across, down)
                bar = QRect(cell.right() + 1 - width, cell.y(), width, cell.height())
                if area.intersects(bar):
                    painter.fillRect(bar, LINE_END_COLOR)

    def _paint_selection(self, painter: QPainter, exposed: QRect) -> None:
        if not self._selected_slots:
            return
        layout = self._layout()
        cols, rows = self._columns(), self._rows()
        # Map each selected slot to its cell. A rectangle selection whose cells
        # fill their bounding box is outlined once, so it reads as the one shape
        # it is; everything else falls back to per-row contiguous runs - a linear
        # run is a run through storage, and drawing it as a box would claim a
        # rectangle the user never picked.
        cells_by_row: dict[int, list[int]] = {}
        for slot in self._selected_slots:
            tile_x, tile_y = layout.slot_to_pos(slot)
            if 0 <= tile_x < cols and 0 <= tile_y < rows:
                cells_by_row.setdefault(tile_y, []).append(tile_x)
        solid = self._solid_rect(cells_by_row) if self._selection_as_rect else None
        area = self._device_area(exposed)
        ring = self._device_width(1)
        with self._device_pixels(painter):
            if solid is not None:
                x0, y0, width, height = solid
                rect = self._device_cell_rect(x0, y0, width, height)
                if rect.intersects(area):
                    paint_selection_outline(painter, rect, width=ring)
                return
            for tile_y, xs in cells_by_row.items():
                xs.sort()
                run_start = prev = xs[0]
                for x in xs[1:] + [-1]:  # -1 sentinel flushes the final run
                    if x == prev + 1:
                        prev = x
                        continue
                    rect = self._device_cell_rect(
                        run_start, tile_y, prev - run_start + 1, 1
                    )
                    if rect.intersects(area):
                        paint_selection_outline(painter, rect, width=ring)
                    run_start = prev = x

    @staticmethod
    def _solid_rect(
        cells_by_row: dict[int, list[int]],
    ) -> tuple[int, int, int, int] | None:
        """``(x, y, columns, rows)`` when the cells fill their bounding box.

        The visible test for "this selection is one rectangle": every row present,
        each holding exactly the same contiguous span. ``None`` for a ragged set,
        which has no single box to draw — a rectangle scrolled half out of view
        included, so the visible part still outlines row by row.
        """
        if not cells_by_row:
            return None
        rows = sorted(cells_by_row)
        if rows[-1] - rows[0] + 1 != len(rows):
            return None
        span = None
        for row in rows:
            xs = sorted(cells_by_row[row])
            if xs[-1] - xs[0] + 1 != len(xs):
                return None  # a gap in this row
            if span is None:
                span = (xs[0], xs[-1])
            elif span != (xs[0], xs[-1]):
                return None  # rows don't line up
        return span[0], rows[0], span[1] - span[0] + 1, len(rows)

    def sizeHint(self):  # noqa: ANN201 — Qt override
        return self.size()
