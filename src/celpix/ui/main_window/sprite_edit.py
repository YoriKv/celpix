"""Edit Subsprites: the Edit Tiles tool read on a sprite map's pieces.

The tool is not a sibling of Edit Tiles but the same one — the same action pair,
the same ``T``, the same ``_stamping`` flag — offered on a sprite object whose
codec declares what its records can hold (``docs/design/sprite-map.md``
§10.1). A sprite's pieces sit at signed pixel offsets and overlap, so no slot
names one; the canvas reports the stamp gestures in **pixels** there
(:meth:`~celpix.ui.canvas.Canvas.set_stamp_in_pixels`) and this mixin reads
them on pieces, resolved through :func:`~celpix.pipeline.pipeline.sprite_hit`
— the resolution the pick and the pen already share.

**The canvas moves; the menu and the keys hold the structure.** A left drag is
the rearrange drag on pieces: a press inside the pick lifts the whole pick, a
press on another piece picks and lifts it, release commits one step and keeps
the pick. The arrows nudge, a right click eyedrops a piece as the held record,
a right drag selects every piece its band touches, and a click on empty sheet
lays the held piece. The four clipboard verbs, Duplicate, the reorder rows and
Mirror About Origin are record ops (:mod:`celpix.core.sprite_edit`), dispatched
on the format's structure kind.

**A fixed layout keeps only the cell fields.** Under the ``fixed`` structure
kind (design §8.4) the drawing routine places every piece, so the canvas picks
but never lifts, a click on empty sheet adds nothing, and every record op here
refuses with :func:`~celpix.core.sprite_edit.fixed_refusal`, worded by whether
the format has flips at all (:meth:`SpriteEditMixin._fixed_refusal`). What
stays is what any tilemap cell has: the tile through the Cell spin, the flips
(where the format has them) through the Tile group, the eyedropper's held
record.

**Every edit is a cell edit.** Each gesture computes a new cell list — the
codec's inverse writes the offsets, the size and the drawn bit — and lands it
through :meth:`~...tilemap_edit.TilemapEditMixin._apply_cells`, which carries
the pick on the undo step. Nothing here writes ``doc.cells`` directly, so a
refused edit (a frame that would not build, an offset the field cannot hold)
is a status-line message and nothing on the stack.

**The geometry is frozen at the press.** Every frame is drawn in one shared
box, so a piece dragged past the edge would grow the box and shift every
frame's slot mid-drag. The drag therefore reads the pointer against the sheet
as it stood at the press, in object coordinates, and the picture re-renders
only when the release lands.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QImage, QKeySequence, QUndoCommand
from PySide6.QtWidgets import QApplication

from celpix.core.errors import PipelineError
from celpix.core.sprite import SizeChoice, Subsprite, range_text
from celpix.core.sprite_edit import (
    SpriteEditError,
    SweepPiece,
    add_subsprite,
    fit_footprint,
    fit_group_delta,
    fixed_refusal,
    move_subsprite,
    record_positions,
    reflect_group,
    remove_subsprites,
    reorder_subsprite,
    split_sweep,
    sweep_footprint,
)
from celpix.core.tilemap import BLANK, Cell, CellGrid, CellOp
from celpix.pipeline import pipeline
from celpix.ui.widgets import counted, make_action

if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.pipeline.pipeline import SpriteSheet
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object

_CTRL = Qt.KeyboardModifier.ControlModifier
_SHIFT = Qt.KeyboardModifier.ShiftModifier

# The arrows' unit step, (dx, dy); Shift scales it to one tile.
_NUDGE_KEYS = {
    Qt.Key.Key_Left: (-1, 0),
    Qt.Key.Key_Right: (1, 0),
    Qt.Key.Key_Up: (0, -1),
    Qt.Key.Key_Down: (0, 1),
}

_DRAG_HINT = "Shift locks an axis, Ctrl snaps to tiles"
_NOTHING_PICKED = "No subsprite picked - click a piece, or right-drag over several."
# Kept to one piece because a several-piece move between frames renumbers the
# records of every piece after each splice, and a refused half-move would leave
# a frame holding pieces the user never dropped there.
_ONE_ACROSS = "Subsprites move between frames one at a time - pick one piece"

# Every op here can be refused by the format, and each refusal is worded for the
# status line already: a record op's own (SpriteEditError), the codec's inverse
# naming the range (ValueError), and a frame list that would not build.
_REFUSALS = (SpriteEditError, ValueError, PipelineError)

_MIRROR_H_TIP = (
    "Flip the picked pieces and reflect their offsets\n"
    "about the frame's origin: x' = -x - w"
)
_MIRROR_V_TIP = (
    "Flip the picked pieces and reflect their offsets\n"
    "about the frame's origin: y' = -y - h"
)
# Pivot 0 sends every piece to the other side of the origin, so on an axis whose
# offsets cannot go negative (FF6's ending frames run 0..127) the row could
# never land; it stays listed, disabled, and its tip says why.
_MIRROR_UNSIGNED_TIP = (
    "Offsets here cannot be negative, so nothing\ncan be mirrored about the origin"
)


# What the stamp is holding, whole: the tile, the record it was taken off, a
# swept brush, and the property row's settings (a record pick disarms the
# eraser in them). See _HeldPickCommand.
HeldPick = tuple[int | None, Cell | None, CellGrid | None, dict]


class _HeldPickCommand(QUndoCommand):
    """The held stamp moving between two picks, as the half of an eyedrop's step
    that is not Palette Row.

    The held stamp is session state and takes no step of its own
    (``docs/design/tilemap-entry.md``), but the sprite eyedrop also moves
    Palette Row, which a save records and so pushes ``set palette row``. Undone
    alone, that step put the row back and left the piece held — the ghost
    then drawn in a row the user never sampled. This rides in the same macro
    (:meth:`SpriteEditMixin._eyedrop_subsprite`) so one Ctrl+Z puts back both.

    The pick has already landed when this is pushed (it is what decides the
    row), so the first ``redo`` is a no-op, as Locate Missing Files' is. Not
    entry-scoped: the held stamp survives an entry switch, so there is nowhere
    to reach.
    """

    def __init__(self, window, before: HeldPick, after: HeldPick) -> None:  # noqa: ANN001
        super().__init__("hold subsprite")
        self._window = window
        self._before, self._after = before, after
        self._landed = True

    def redo(self) -> None:
        if self._landed:
            self._landed = False
            return
        with self._window._undo_apply():
            self._window._apply_held_pick(self._after)

    def undo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_held_pick(self._before)


@dataclass
class SubspriteDrag:
    """A left gesture on a sprite's pieces, from the press to the release.

    ``sheet`` is the layout at the press, which every pointer position is read
    against until the release (the module docstring says why). ``grab`` is the
    record the press landed on and ``frame`` the slot it was in. Nothing is
    lifted until the pointer leaves the press pixel — a press and release in
    place is a **click**, which cycles the pick rather than moving anything —
    so ``records``/``pieces`` are empty until then.
    """

    press: tuple[int, int]
    sheet: SpriteSheet
    frame: int
    grab: int
    modifiers: Qt.KeyboardModifier
    lifted: bool = False
    records: tuple[int, ...] = ()
    pieces: tuple[Subsprite, ...] = ()
    homes: tuple[int, ...] = ()  # each piece's own frame
    image: QImage | None = None
    image_at: tuple[int, int] = (0, 0)  # object coords of the float's corner
    delta: tuple[int, int] = (0, 0)
    target: int = 0
    valid: bool = True
    # A move into another frame, tried once per frame the pointer visits: the
    # cells and the piece's new record, or the refusal's text.
    trials: dict[int, tuple[list[Cell], int] | str] = field(default_factory=dict)


class SpriteEditMixin(_Host):
    """The sprite reading of the Edit Tiles tool: gestures, keys and record ops.

    A slice of :class:`~celpix.ui.main_window.window.MainWindow`, not a
    standalone object. See the module docstring for what it owns.
    """

    # -- state & construction ----------------------------------------------
    def _init_sprite_edit(self) -> None:
        """Seed the tool's sprite state; called from the window's ``__init__``
        before the menus, which build the Edit rows."""
        self._subsprite_drag: SubspriteDrag | None = None
        # Which run of arrow nudges the next one belongs to, so a held key is
        # one undo step (``TilemapCellsCommand``'s ``run``). Bumped by every
        # press, tool change and other key — the text window's rule.
        self._nudge_run = 0
        # The sheet pixel under the pointer while armed (None off the canvas):
        # where the ghost sits and which frame a paste with no pick lands in.
        self._subsprite_hover: tuple[int, int] | None = None
        # The offsets of the pieces the last subsprite copy put in the cell
        # buffer, beside the buffer itself: a paste lands at them only while
        # the buffer is still that copy, not one a grid map's copy replaced.
        self._subsprite_clip: tuple[CellGrid, tuple[tuple[int, int], ...]] | None = None
        # The ghost's last landing and what it rendered, so a hover that stays
        # on one tile does not re-run the add it previews — beside the document
        # and the cell list it was rendered over, held rather than keyed by
        # id(): a list an edit frees can be reallocated at the same address,
        # and an id match would show the stale ghost.
        self._subsprite_ghost: tuple[
            tuple, object, object, tuple[QImage, tuple[int, int]] | None
        ] = ((), None, None, None)
        # The piece a template lands as, probed the same way and cached on
        # the same terms (:meth:`_probe_piece`): the template and the pair it
        # was read under, beside the document and its cell list.
        self._piece_probe: tuple[tuple, object, object, Subsprite | None] = (
            (),
            None,
            None,
            None,
        )
        # The rows of IDs the held brush was swept over in the tile source
        # panel, ``None`` where the sweep overhung the run — what the split
        # into pieces reads (:meth:`_sweep_pieces`), since the brush itself
        # holds a blank for a hole and a blank is also tile 0. Validated
        # against the brush rather than cleared wherever it is replaced.
        self._swept_rows: list[list[int | None]] | None = None
        self._subsprite_actions: tuple = ()

    def _connect_sprite_edit_canvas(self) -> None:
        """Wire the canvas's pixel stamp gestures (called once it exists)."""
        canvas = self._canvas
        canvas.stamp_pixel_pressed.connect(self._on_subsprite_pressed)
        canvas.stamp_pixel_moved.connect(self._on_subsprite_moved)
        canvas.stamp_pixel_released.connect(self._on_subsprite_released)
        canvas.stamp_pixel_area_picked.connect(self._on_subsprite_area_picked)
        canvas.stamp_pixel_hovered.connect(self._on_subsprite_hovered)
        canvas.stamp_pixel_cancelled.connect(self._on_subsprite_cancelled)

    def _build_subsprite_actions(self, menu) -> None:  # noqa: ANN001 — a QMenu
        """The Edit rows the tool grows on a sprite map.

        Their keys are **display-only** (a widget-context shortcut that never
        fires): Alt+Up/Down and Ctrl+D are the Files pane's own keys there, and
        a window-wide binding would take them from that list while it has focus.
        So the working binding is the app-wide key filter
        (:meth:`_subsprite_key`), which already yields to a focused list, and the
        rows are where the menu and the F1 guide read the keys from.
        """
        widget = Qt.ShortcutContext.WidgetShortcut
        specs = (
            (
                "_subsprite_forward_action",
                "Bring Subsprite Forward",
                "Alt+Up",
                lambda: self._reorder_subsprite("forward"),
                "Draw the picked piece one step further forward\n"
                "among its frame's pieces",
            ),
            (
                "_subsprite_backward_action",
                "Send Subsprite Backward",
                "Alt+Down",
                lambda: self._reorder_subsprite("backward"),
                "Draw the picked piece one step further back\namong its frame's pieces",
            ),
            (
                "_subsprite_front_action",
                "Bring Subsprite to Front",
                "Alt+Shift+Up",
                lambda: self._reorder_subsprite("front"),
                "Draw the picked piece in front of its frame's others",
            ),
            (
                "_subsprite_back_action",
                "Send Subsprite to Back",
                "Alt+Shift+Down",
                lambda: self._reorder_subsprite("back"),
                "Draw the picked piece behind its frame's others",
            ),
            (
                "_subsprite_duplicate_action",
                "Duplicate Subsprites",
                "Ctrl+D",
                self._duplicate_subsprites,
                "Copy the picked pieces one tile along,\nand pick the copies",
            ),
            (
                "_subsprite_mirror_h_action",
                "Mirror Frame About Origin Horizontally",
                None,
                lambda: self._mirror_about_origin(horizontal=True),
                _MIRROR_H_TIP,
            ),
            (
                "_subsprite_mirror_v_action",
                "Mirror Frame About Origin Vertically",
                None,
                lambda: self._mirror_about_origin(horizontal=False),
                _MIRROR_V_TIP,
            ),
        )
        menu.addSeparator()
        actions = []
        for name, text, key, slot, tip in specs:
            action = make_action(
                self,
                text,
                slot,
                menu=menu,
                tip=tip,
                shortcut=None if key is None else QKeySequence(key),
                context=widget if key is not None else None,
                enabled=False,
            )
            action.setVisible(False)
            setattr(self, name, action)
            actions.append(action)
        self._subsprite_actions = tuple(actions)
        # The pick moves without a refresh, so the rows are re-decided when the
        # menu opens as well as on the refresh path (_sync_stamp_actions).
        menu.aboutToShow.connect(self._sync_subsprite_actions)

    def _sync_subsprite_actions(self) -> None:
        """Show the rows on a sprite map; enable them armed, with a pick.

        Every row is a structural or geometric op, so a fixed layout keeps them
        visible but disabled: the menu still says what the tool is, and the key
        that would have fired one says why it did not (:meth:`_subsprite_key`).

        A Mirror About Origin row also needs its axis to reach below zero: the
        pivot is the origin, so on unsigned offsets every mirrored piece lands
        negative and the row could only refuse.
        """
        doc = self._doc
        on_sprite = doc is not None and doc.is_sprite
        live = (
            on_sprite
            and self._stamping
            and not self._fixed_layout()
            and bool(self._picked_subsprites())
        )
        for action in self._subsprite_actions:
            action.setVisible(on_sprite)
            action.setEnabled(live)
        limits = self._subsprite_limits()
        for action, axis, tip in (
            (self._subsprite_mirror_h_action, "x_range", _MIRROR_H_TIP),
            (self._subsprite_mirror_v_action, "y_range", _MIRROR_V_TIP),
        ):
            # A fixed layout's empty ranges say nothing about sign; it is
            # disabled above for its own reason, under the row's own tip.
            unsigned = (
                limits is not None
                and limits.structure != "fixed"
                and getattr(limits, axis).start >= 0
            )
            action.setEnabled(live and not unsigned)
            action.setToolTip(_MIRROR_UNSIGNED_TIP if unsigned else tip)

    # -- asking the format ---------------------------------------------------
    def _sprite_tool_live(self) -> bool:
        doc = self._doc
        return self._stamping and doc is not None and doc.is_sprite

    def _fixed_layout(self) -> bool:
        """Whether this sprite map's pieces sit where the drawing routine puts
        them — the ``fixed`` kind, editable in its cell fields alone."""
        limits = self._subsprite_limits()
        return limits is not None and limits.structure == "fixed"

    def _cells_flip(self) -> bool:
        """Whether this format's cells carry a flip bit at all
        (:meth:`~...tilemap_edit.TilemapEditMixin._cell_fields`) — FF6's pose
        tables carry none, and there no flip box or Tile group is offered, so
        the fixed layout's words must not promise one."""
        fields = self._cell_fields()
        return "flip_h" in fields or "flip_v" in fields

    def _fixed_refusal(self) -> str:
        """The fixed layout's refusal, in this format's terms."""
        return fixed_refusal(flips=self._cells_flip())

    def _refuse_fixed(self) -> bool:
        """True, with the reason on the status bar, under a fixed layout."""
        if not self._fixed_layout():
            return False
        self.statusBar().showMessage(self._fixed_refusal())
        return True

    def _sprite_ops(self):  # noqa: ANN202 — (limits, place, assign) or None
        """Everything a record op needs, or None with the reason said.

        The codec's inverse as the property row binds it
        (:meth:`~...tilemap_edit.TilemapEditMixin._place_subsprite`,
        :meth:`~...tilemap_edit.TilemapEditMixin._assign_frames`), so a drag
        and a typed offset write the same bits the same way.
        """
        limits = self._subsprite_limits()
        if limits is None:
            self._refuse_view_only()
            return None
        return limits, self._place_subsprite, self._assign_frames

    def _frame_cells(self, cells: list[Cell]) -> list:
        """The frames ``cells`` would build, for an op chained on another.

        Encoded over a context copy first, the order ``_apply_cells`` trials an
        edit in: a counted format's encode is what states the sizes the frames
        are cut at.
        """
        doc = self._doc
        assert doc is not None and doc.tilemap_config is not None
        trial = doc.tilemap_ctx.copy()
        preset = doc.tilemap_config.interpret_preset_id
        pipeline.encode_cells(cells, preset, self._registry, trial)
        return pipeline.sprite_frames_of(cells, preset, self._registry, trial)

    def _add_pieces(
        self, specs: Sequence[tuple[int, Cell, int, int]], *, check: bool = True
    ) -> tuple[list[Cell], list[int], list]:
        """``specs`` — ``(frame, template, x, y)`` each — added in order.

        Returns the cells, every new piece's record, and the frames the cells
        build. Raises what the op or the codec refuses, and what the **bank**
        refuses: a piece spending a tile the tile source does not reach
        (:func:`~celpix.core.sprite_edit.fit_footprint`), read off the built
        frames because only they say which tiles a template's size bits spend.
        Each add after the first re-frames the cells, since the next free slot
        and the run each frame owns are read off the frames; and under the
        inserting kinds an insert shifts every record at or after it, the
        pieces already added included.
        """
        ops = self._sprite_ops()
        if ops is None:
            raise SpriteEditError("This sprite map is view-only")
        limits, place, assign = ops
        doc = self._doc
        cells = list(doc.cells)
        frames = doc.sprite_frames or []
        added: list[int] = []
        for count, (frame, template, x, y) in enumerate(specs):
            if count:
                frames = self._frame_cells(cells)
            cells, at = add_subsprite(
                cells,
                frames,
                limits,
                frame,
                template,
                x=x,
                y=y,
                size=None,
                place=place,
                assign=assign,
            )
            if limits.structure != "slots":
                added = [r + 1 if r >= at else r for r in added]
            added.append(at)
        built = self._frame_cells(cells)
        if check:
            positions = record_positions(built)
            reach = self._tile_reach()
            for record in added:
                place = positions.get(record)
                if place is not None:
                    fit_footprint(built[place[0]][place[1]], reach)
        return cells, added, built

    def _tile_reach(self) -> Sequence[int]:
        """Every tile ID the bound source resolves, in the record's numbers."""
        return pipeline.tile_source_span(
            self._doc, self._cell_index_limit(), self._cell_index_runs()
        )

    def _footprint_refusal(
        self, cells: list[Cell], records: Sequence[int]
    ) -> str | None:
        """Why ``records``, as ``cells`` now point them, spend a tile the bank
        does not reach — or None where every piece fits.

        The add's check (:meth:`_add_pieces`) asked about pieces already there,
        for the **retile** a tile source click makes: a record pointed at a new
        tile keeps its size, so a 2x2 pointed at the last tile of a row spends
        three the bank has not got (:meth:`~...tilemap_edit.TilemapEditMixin.
        _set_cell_index`). Read off the frames the cells would build, as the
        add reads it, because only they say which tiles a record's size bits
        spend. The codec's own refusals are left to ``_apply_cells``, which
        states them.
        """
        if self._doc is None or self._doc.tilemap_config is None:
            return None
        try:
            built = self._frame_cells(cells)
        except PipelineError:
            return None
        positions = record_positions(built)
        reach = self._tile_reach()
        for record in records:
            place = positions.get(record)
            if place is None:
                continue
            try:
                fit_footprint(built[place[0]][place[1]], reach)
            except SpriteEditError as exc:
                return self._refusal_text(exc)
        return None

    # -- geometry ------------------------------------------------------------
    @staticmethod
    def _frame_slot_at(sheet: SpriteSheet, x: int, y: int) -> int | None:
        """The frame slot the sheet pixel is in, or None off every frame."""
        _left, _top, width, height = sheet.box
        if not (0 <= x < sheet.across * width and 0 <= y < sheet.down * height):
            return None
        at = (y // height) * sheet.across + x // width
        return at if at < sheet.frames else None

    @staticmethod
    def _object_at(sheet: SpriteSheet, x: int, y: int) -> tuple[int, int]:
        """The sheet pixel in its frame's object coordinates."""
        left, top, width, height = sheet.box
        return x % width + left, y % height + top

    @staticmethod
    def _slot_origin(sheet: SpriteSheet, at: int) -> tuple[int, int]:
        """Where object (0, 0) of frame slot ``at`` sits on the sheet."""
        left, top, width, height = sheet.box
        return (at % sheet.across) * width - left, (at // sheet.across) * height - top

    def _sprite_tile_size(self) -> tuple[int, int]:
        doc = self._doc
        return max(1, doc.tile_width), max(1, doc.tile_height)

    def _render_pieces(
        self, pieces: Sequence[Subsprite]
    ) -> tuple[QImage, tuple[int, int]] | None:
        """``pieces`` drawn as the sheet draws them, cropped to their own box.

        Through :func:`~celpix.pipeline.pipeline.sprite_image` itself over a
        shallow copy of the document holding just these pieces as its one
        frame — the strip's own walk, flips, row bias and transparency, so the
        float and the ghost cannot look different from what lands. The copy
        shares the tile bank's cache, so nothing is decoded again. Index 0 is
        painted transparent: a piece is carried over the sheet, and its holes
        must show what is under it. Returns the image and the object
        coordinates of its top-left.
        """
        doc = self._doc
        if doc is None or not pieces:
            return None
        trial = copy.copy(doc)
        trial.sprite_frames = [tuple(pieces)]
        try:
            grid, sheet = pipeline.sprite_image(trial, self._registry, 1)
        except (KeyError, PipelineError):
            return None
        image = self._paint_grid(
            grid, pinned=doc.folds_palette_rows, transparent_zero=True
        )
        tile_w, tile_h = self._sprite_tile_size()
        spans = [(sub.x, sub.y, *sub.pixels(tile_w, tile_h)) for sub in pieces]
        x0 = min(x for x, _, _, _ in spans)
        y0 = min(y for _, y, _, _ in spans)
        x1 = max(x + w for x, _, w, _ in spans)
        y1 = max(y + h for _, y, _, h in spans)
        left, top = sheet.box[:2]
        return image.copy(QRect(x0 - left, y0 - top, x1 - x0, y1 - y0)), (x0, y0)

    # -- the left button -----------------------------------------------------
    def _on_subsprite_pressed(
        self,
        x: int,
        y: int,
        button: object,
        modifiers: Qt.KeyboardModifier | None = None,
    ) -> None:
        """A press: lift what is under it, eyedrop it, add, or clear the pick.

        The piece a press is *on* is the first of the stack under the pointer
        that is already picked, or the front one: a press over a stack whose
        second piece is picked means that piece, or a click there could never
        cycle past it — the press would re-pick the front one every time.

        Under a fixed layout a press on a piece is a pick and nothing more,
        and a press on empty sheet with a tile held says why nothing is added.
        """
        if not self._sprite_tool_live():
            return
        self._end_nudge_run()
        if button == Qt.MouseButton.RightButton:
            self._eyedrop_subsprite(x, y)
            return
        if button != Qt.MouseButton.LeftButton:
            return
        mods = QApplication.keyboardModifiers() if modifiers is None else modifiers
        doc = self._doc
        stack = [
            hit
            for hit in pipeline.sprite_hits(
                doc, self._registry, self._tilemap_columns(), x, y
            )
            if hit.piece.record is not None
        ]
        fixed = self._fixed_layout()
        if fixed and stack:
            # Nothing to lift, so the press is the click it would otherwise
            # become on release: the pick mixin's rule, modifiers and all.
            self._on_pixel_picked(x, y, mods)
            return
        if not stack:
            if self._held_tile_id() is not None:
                if fixed:
                    self.statusBar().showMessage(self._fixed_refusal())
                else:
                    self._add_held_subsprites(x, y, bool(mods & _CTRL))
            elif not mods & _CTRL:
                # A toggle that misses changes nothing, as in a list.
                self._clear_pick_said()
            return
        picked = set(self._picked_records)
        hit = next((h for h in stack if h.piece.record in picked), None)
        if hit is None:
            hit = stack[0]
            if not mods & (_CTRL | _SHIFT):
                # A fresh pick, so a stale cycle anchor must not make the
                # click that follows step past the piece just taken.
                self._pick_tile, self._pick_depth = None, 0
                self._set_picked_records([hit.piece.record], frame=hit.frame)
        sheet = self._sprite_sheet()
        if sheet is None:
            return
        self._subsprite_drag = SubspriteDrag(
            press=(x, y),
            sheet=sheet,
            frame=hit.frame,
            grab=hit.piece.record,
            modifiers=mods,
            target=hit.frame,
        )
        self._sync_subsprite_preview()

    def _lift_subsprites(self, drag: SubspriteDrag) -> bool:
        """Take the pick into the air: the pieces, their homes and the float.

        A press with Ctrl or Shift left the pick alone (it might have been a
        toggle); a drag out of it means the pressed piece, so it is picked
        plainly here. The float holds the pieces of the pressed frame only —
        one image in one frame's coordinates — while the drop boxes outline
        every piece, wherever its frame is.
        """
        if drag.grab not in self._picked_records:
            self._pick_tile, self._pick_depth = None, 0
            self._set_picked_records([drag.grab], frame=drag.frame)
        drawn = self._picked_subsprites()
        if not drawn:
            return False
        positions = self._record_positions()
        drag.records = tuple(record for record, _ in drawn)
        drag.pieces = tuple(sub for _, sub in drawn)
        drag.homes = tuple(positions[record][0] for record in drag.records)
        rendered = self._render_pieces(
            [
                sub
                for sub, home in zip(drag.pieces, drag.homes, strict=True)
                if home == drag.frame
            ]
        )
        if rendered is not None:
            drag.image, drag.image_at = rendered
        drag.lifted = True
        return True

    def _on_subsprite_moved(
        self, x: int, y: int, modifiers: Qt.KeyboardModifier | None = None
    ) -> None:
        drag = self._subsprite_drag
        if drag is None or not self._sprite_tool_live():
            return
        if not drag.lifted:
            if (x, y) == drag.press or not self._lift_subsprites(drag):
                return
        mods = QApplication.keyboardModifiers() if modifiers is None else modifiers
        self._update_subsprite_drag(drag, x, y, mods)

    def _update_subsprite_drag(
        self, drag: SubspriteDrag, x: int, y: int, mods: Qt.KeyboardModifier
    ) -> None:
        """Re-aim the float and the drop boxes at the pointer, and say where.

        The delta is in **object** coordinates against the press-time sheet,
        so a pointer in another frame's slot reads as the same offset there —
        the "same object coordinates plus the delta" a cross-frame move lands
        at — and inside the pressed frame it is simply the pointer's delta.
        """
        limits = self._subsprite_limits()
        if limits is None:
            return
        sheet = drag.sheet
        target = self._frame_slot_at(sheet, x, y)
        if target is None:
            # Off every frame (a partial last row): stay in the press's frame
            # and read the pointer as a plain pixel delta.
            target = drag.frame
            dx, dy = x - drag.press[0], y - drag.press[1]
        else:
            ox, oy = self._object_at(sheet, x, y)
            px, py = self._object_at(sheet, *drag.press)
            dx, dy = ox - px, oy - py
        if mods & _SHIFT:
            if abs(dx) >= abs(dy):
                dy = 0
            else:
                dx = 0
        if mods & _CTRL:
            tile_w, tile_h = self._sprite_tile_size()
            dx, dy = tile_w * round(dx / tile_w), tile_h * round(dy / tile_h)
        refusal = None
        try:
            fx, fy = fit_group_delta(drag.pieces, dx, dy, limits)
        except SpriteEditError as exc:
            # A piece already outside the range: no delta is a clamp of it, so
            # the drop is refused with the piece named, not pinned in place.
            fx, fy, refusal = 0, 0, self._refusal_text(exc)
        drag.delta, drag.target = (fx, fy), target
        if refusal is None and target != drag.frame:
            refusal = self._cross_frame_refusal(drag, target)
        drag.valid = refusal is None
        self._show_subsprite_drag(drag)
        clamped = None
        if (fx, fy) != (dx, dy) and limits is not None:
            clamped = limits.x_range if fx != dx else limits.y_range
        self.statusBar().showMessage(
            self._drag_status(drag, clamped=clamped, refusal=refusal)
        )

    def _cross_frame_refusal(self, drag: SubspriteDrag, target: int) -> str | None:
        """Why the pick cannot move into ``target``, or None where it can.

        Tried by running the move itself once per frame the pointer visits, so
        the red outline and the release cannot disagree about a full frame.
        """
        if len(drag.records) != 1:
            return _ONE_ACROSS
        if target not in drag.trials:
            ops = self._sprite_ops()
            doc = self._doc
            if ops is None or doc is None:
                return "This sprite map is view-only"
            limits, place, assign = ops
            try:
                drag.trials[target] = move_subsprite(
                    list(doc.cells),
                    doc.sprite_frames or [],
                    limits,
                    drag.records[0],
                    target,
                    place=place,
                    assign=assign,
                )
            except _REFUSALS as exc:
                drag.trials[target] = self._refusal_text(exc)
        tried = drag.trials[target]
        return tried if isinstance(tried, str) else None

    def _show_subsprite_drag(self, drag: SubspriteDrag) -> None:
        fx, fy = drag.delta
        sheet = drag.sheet
        tile_w, tile_h = self._sprite_tile_size()
        rects = []
        for sub, home in zip(drag.pieces, drag.homes, strict=True):
            # A piece moving into another frame lands in that frame's slot;
            # the rest of a several-frame pick moves within its own.
            at = drag.target if home == drag.frame else home
            ox, oy = self._slot_origin(sheet, at)
            wide, tall = sub.pixels(tile_w, tile_h)
            rects.append(QRect(ox + sub.x + fx, oy + sub.y + fy, wide, tall))
        self._canvas.set_drop_rects(rects, valid=drag.valid)
        if drag.image is not None:
            ox, oy = self._slot_origin(sheet, drag.target)
            self._canvas.set_float(
                drag.image, ox + drag.image_at[0] + fx, oy + drag.image_at[1] + fy
            )

    def _drag_status(
        self, drag: SubspriteDrag, *, clamped: range | None, refusal: str | None
    ) -> str:
        fx, fy = drag.delta
        if refusal is not None:
            return f"{refusal} - release puts it back"
        if len(drag.pieces) == 1:
            sub = drag.pieces[0]
            position = self._record_positions().get(drag.records[0], (0, 0))[1]
            where = f" in frame {drag.target}" if drag.target != drag.frame else ""
            said = (
                f"Moving subsprite {position}{where}: ({sub.x:+d}, {sub.y:+d}) -> "
                f"({sub.x + fx:+d}, {sub.y + fy:+d})"
            )
        else:
            said = f"Moving {len(drag.pieces)} subsprites by ({fx:+d}, {fy:+d})"
        if clamped is not None:
            said += f" - stopped at the edge ({_range_text(clamped)})"
        return f"{said} - {_DRAG_HINT}"

    def _on_subsprite_released(
        self, x: int, y: int, modifiers: Qt.KeyboardModifier | None = None
    ) -> None:
        """Commit the move as one step — or, for a click, cycle the pick."""
        drag = self._subsprite_drag
        if drag is None or not self._sprite_tool_live():
            self._abort_subsprite_drag()
            return
        if not drag.lifted:
            self._subsprite_drag = None
            # A click: the pick mixin's own rule, cycling down the stack on a
            # plain one and toggling or spanning with the modifiers the press
            # carried.
            self._on_pixel_picked(*drag.press, drag.modifiers)
            return
        mods = QApplication.keyboardModifiers() if modifiers is None else modifiers
        self._update_subsprite_drag(drag, x, y, mods)
        self._abort_subsprite_drag()
        if not drag.valid:
            self._announce_subsprite()
            return
        if drag.target != drag.frame:
            self._commit_cross_frame(drag)
            return
        fx, fy = drag.delta
        if (fx, fy) == (0, 0):
            self._announce_subsprite()
            return
        ops = self._sprite_ops()
        if ops is None:
            return
        _limits, place, _assign = ops
        cells = list(self._doc.cells)
        picked = list(self._picked_records)
        try:
            for record, sub in zip(drag.records, drag.pieces, strict=True):
                cells[record] = place(cells[record], x=sub.x + fx, y=sub.y + fy)
        except ValueError as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        if self._apply_cells(cells, "move subsprites", pick=(picked, picked)):
            self.statusBar().showMessage(
                f"Moved {counted(len(drag.records), 'subsprite')} by ({fx:+d}, {fy:+d})"
            )

    def _commit_cross_frame(self, drag: SubspriteDrag) -> None:
        tried = drag.trials.get(drag.target)
        ops = self._sprite_ops()
        if ops is None or tried is None or isinstance(tried, str):
            return
        _limits, place, _assign = ops
        cells, record = list(tried[0]), tried[1]
        sub = drag.pieces[0]
        fx, fy = drag.delta
        try:
            cells[record] = place(cells[record], x=sub.x + fx, y=sub.y + fy)
        except ValueError as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        before = list(self._picked_records)
        if self._apply_cells(cells, "move subsprite", pick=(before, [record])):
            self.statusBar().showMessage(
                f"Moved subsprite to frame {drag.target} at "
                f"({sub.x + fx:+d}, {sub.y + fy:+d})"
            )

    def _on_subsprite_cancelled(self) -> None:
        if self._abort_subsprite_drag():
            self._announce_subsprite()

    def _abort_subsprite_drag(self) -> bool:
        """Put a carried pick back down, pushing nothing; True if one was live.

        Nothing is previewed on the document — the float and the drop boxes
        are canvas overlays — so abandoning the drag is taking those down
        (:meth:`~...pixel_edit.PixelEditMixin._abort_live_gestures` calls
        this ahead of any apply).
        """
        drag = self._subsprite_drag
        if drag is None:
            return False
        self._subsprite_drag = None
        if drag.lifted:
            self._canvas.set_float(None)
            self._canvas.set_drop_rects(None)
        self._sync_subsprite_preview()
        return True

    # -- the right button ----------------------------------------------------
    def _eyedrop_subsprite(self, x: int, y: int) -> None:
        """A right click: hold the piece under it as the record a click adds.

        The whole record, opaque bits and all, as the stamp's eyedropper takes
        a cell (:meth:`~...stamp_tool.StampToolMixin._pick_tile_at`) — and its
        palette row into Palette Row, which is the row the held piece is shown
        and laid in.

        Moving Palette Row is a step, as the grid eyedropper's is, and the hold
        rides it (:class:`_HeldPickCommand`): an undo that put the row back but
        kept the piece would leave a half of the gesture standing. A pick that
        leaves the row where it was pushes nothing, the hold alone being session
        state.
        """
        doc = self._doc
        hit = pipeline.sprite_hit(doc, self._registry, self._tilemap_columns(), x, y)
        record = None if hit is None else hit.piece.record
        if record is None or not 0 <= record < len(doc.cells or ()):
            self.statusBar().showMessage("No subsprite here to pick.")
            return
        cell = doc.cells[record]
        if cell.index not in self._tile_reach():
            self._clear_source_tile()
            self.statusBar().showMessage(
                f"Tile ${cell.index:X} is not in the tile source - nothing picked."
            )
            return
        # The held piece is now what the next click lays, so it is what the
        # row and the Tile group describe: the pick goes (:meth:`_drop_pick_for_held`).
        self._drop_pick_for_held()
        row = None
        if doc.cells_carry_palette_rows:
            row = self._drawn_palette_row(cell.palette_row)
        spin = self._palette_row
        moves = row is not None and (
            max(spin.minimum(), min(row, spin.maximum())) != spin.value()
        )
        if not moves:
            # Nothing a save records moves, so the hold is the session state it
            # is everywhere else and takes no step.
            self._set_source_tile(cell.index, cell)
        else:
            # Palette Row's step carries the hold with it (_HeldPickCommand).
            before = self._held_pick()
            self._undo_stack.beginMacro("pick subsprite")
            try:
                self._set_source_tile(cell.index, cell)
                self._push_command(_HeldPickCommand(self, before, self._held_pick()))
                spin.setValue(row)
            finally:
                self._undo_stack.endMacro()
        tail = "" if row is None else f", palette row {row}"
        # A fixed layout adds nothing on a click, so the hint would mislead.
        hint = "." if self._fixed_layout() else " - click empty sheet to add it."
        self.statusBar().showMessage(
            f"Holding subsprite {hit.subsprite} of frame {hit.frame} "
            f"(tile ${cell.index:X}{tail}){hint}"
        )

    def _held_pick(self) -> HeldPick:
        return (
            self._source_tile_id,
            self._source_cell,
            self._stamp_brush,
            dict(self._stamp_attrs),
        )

    def _apply_held_pick(self, state: HeldPick) -> None:
        """Hold ``state`` again — one half of :class:`_HeldPickCommand`.

        The fields :meth:`~...tile_source_dock.TileSourceDockMixin.
        _set_source_tile` writes, set back whole rather than re-picked: a
        re-pick would seed the row's settings from the record it displaces,
        which is the gesture's side effect and not a state to return to.
        """
        tile_id, cell, brush, attrs = state
        self._source_tile_id, self._source_cell = tile_id, cell
        self._stamp_brush = brush
        self._stamp_attrs.clear()
        self._stamp_attrs.update(attrs)
        self._tile_source_pushing = True
        try:
            if tile_id is None:
                self._tile_source_panel.clear_selection()
            else:
                self._tile_source_panel.select_id(tile_id)
        finally:
            self._tile_source_pushing = False
        self._after_pick_change()

    def _on_subsprite_area_picked(self, x0: int, y0: int, x1: int, y1: int) -> None:
        """A right drag: pick every piece whose box the band **touches**.

        Touches rather than encloses, stated because editors split evenly
        between the two (``sprite-map.md`` §10.2) — and touching is the one
        that reaches a piece hidden under another without sweeping its whole
        box. Replaces the pick, in frame and draw order.
        """
        if not self._sprite_tool_live():
            return
        self._end_nudge_run()
        doc, sheet = self._doc, self._sprite_sheet()
        if sheet is None:
            return
        band = QRect(x0, y0, x1 - x0 + 1, y1 - y0 + 1)
        tile_w, tile_h = self._sprite_tile_size()
        found, last = [], None
        for at, frame in enumerate(doc.shown_frames):
            ox, oy = self._slot_origin(sheet, at)
            for sub in frame:
                if sub.record is None:
                    continue
                wide, tall = sub.pixels(tile_w, tile_h)
                if band.intersects(QRect(ox + sub.x, oy + sub.y, wide, tall)):
                    found.append(sub.record)
                    last = at
        self._pick_tile, self._pick_depth = None, 0
        # The primary is the last piece found, so its frame is the one the
        # band picked it in (a record drawn in several frames is read there).
        self._set_picked_records(found, frame=last)
        if not found:
            self.statusBar().showMessage("No subsprite under the band.")

    # -- adding --------------------------------------------------------------
    def _subsprite_landing(
        self, x: int, y: int, pixel: bool
    ) -> tuple[int, int, int] | None:
        """``(frame, x, y)`` a click at the sheet pixel adds at, or None.

        Snapped to the tile grid in object coordinates unless ``pixel`` (Ctrl):
        pieces start on the grid and are nudged off it.
        """
        sheet = self._sprite_sheet()
        if sheet is None:
            return None
        frame = self._frame_slot_at(sheet, x, y)
        if frame is None:
            return None
        ox, oy = self._object_at(sheet, x, y)
        if not pixel:
            tile_w, tile_h = self._sprite_tile_size()
            ox, oy = ox - ox % tile_w, oy - oy % tile_h
        return frame, ox, oy

    def _drop_pick_for_held(self) -> None:
        """A tile taken for placing drops the pick.

        A sheet sweep in the tile source panel and the eyedropper both end
        with a piece *held*, and the property row and the Tile group follow
        the pick while there is one (:meth:`~...cell_props_bar.
        CellPropsMixin._cell_props_target`) — so without this the controls
        would go on describing the pieces last pointed at while the user is
        setting up the one the next click lays. The grid's own exclusivity,
        where arming the tool clears the selection, read on a tool that both
        picks and places: whichever was pointed at last is the target. Only
        while the tool is live — outside it nothing places, and the held tile
        is a reading beside the pick rather than a rival to it. A single sheet
        **click** is the exception: with a pick it retiles the picked pieces
        and leaves them picked (:meth:`~...tile_source_dock.
        TileSourceDockMixin._on_tile_source_selected`), so it reaches here only
        with nothing to drop.
        """
        if self._sprite_tool_live() and self._picked_records:
            self._set_picked_records([])

    def _held_lays_brush(self) -> bool:
        """Whether a click lays a sheet-swept brush — the pieces
        :meth:`_sweep_pieces` splits it into — rather than the one held piece.
        A brush taken off a grid map's canvas carries a record and lays that
        record alone, as :meth:`_held_specs` reads it."""
        brush = self._stamp_brush
        return brush is not None and len(brush) > 1 and self._source_cell is None

    def _held_template(self) -> Cell | None:
        """The cell a click lays as one piece, or None with nothing held.

        The cell the stamp itself would lay
        (:meth:`~...stamp_tool.StampToolMixin._stamp_cell` over a blank): an
        eyedropped record whole, size bits and all, or a sheet pick's index
        with the property row's settings — its flips through the stamp's own
        path, and its **size** through the codec, since the size lives in
        ``flags`` on the format's own terms and only the codec can write it
        there. A held record keeps its own size as it keeps its own flips: the
        setting is the sheet pick's, and a Size edit on a held record rewrites
        the record instead (:meth:`~...cell_props_bar.CellPropsMixin.
        _set_held_size`).
        """
        held = self._held_tile_id()
        if held is None:
            return None
        cell = self._stamp_cell(held, BLANK)
        size = self._stamp_attrs.get("size")
        limits = self._subsprite_limits()
        if (
            size is not None
            and self._source_cell is None
            and limits is not None
            and size in (limits.size or ())
        ):
            try:
                cell = self._place_subsprite(cell, size=size)
            except ValueError:
                pass  # a size the format cannot spell; the row's sync prunes it
        return cell

    def _held_specs(
        self, frame: int, x: int, y: int
    ) -> list[tuple[int, Cell, int, int]] | None:
        """What a click lays at ``(x, y)`` in ``frame``, as add specs.

        The template is :meth:`_held_template`. A brush swept off the tile
        source sheet lays the pieces :meth:`_sweep_pieces` splits it into —
        each the row's flips over its first tile, at the size the split
        states, stepped by the tile size to where it sat in the sweep.
        """
        held = self._held_tile_id()
        if held is None:
            return None
        if self._held_lays_brush():
            tile_w, tile_h = self._sprite_tile_size()
            specs = []
            for piece in self._sweep_pieces():
                cell = self._stamp_cell(piece.first, BLANK)
                if piece.size is not None:
                    cell = self._place_subsprite(cell, size=piece.size)
                specs.append(
                    (frame, cell, x + piece.dx * tile_w, y + piece.dy * tile_h)
                )
            return specs or None
        return [(frame, self._held_template(), x, y)]

    def _sweep_rows(self) -> list[list[int | None]]:
        """The held brush as rows of tile IDs, ``None`` for a swept hole.

        The panel's rows where they still describe the brush — the same shape,
        the same ID in every square that has one — else the brush's own
        indices, which is a sweep with no holes.
        """
        brush = self._stamp_brush
        rows = self._swept_rows
        if (
            rows is not None
            and len(rows) == brush.height
            and all(len(row) == brush.width for row in rows)
            and all(
                tile is None or tile == brush.get(x, y).index
                for y, row in enumerate(rows)
                for x, tile in enumerate(row)
            )
        ):
            return rows
        return [
            [brush.get(x, y).index for x in range(brush.width)]
            for y in range(brush.height)
        ]

    def _sweep_pieces(self) -> list[SweepPiece]:
        """The pieces the held brush lays, split by
        :func:`~celpix.core.sprite_edit.split_sweep`.

        The size choices are the codec's, each resolved to the shape it spells
        at the pair in force; which walk the format spends tiles along is read
        off a probe of the first swept tile, since only the codec's frames say
        it. With no probe — the sheet reaches nothing — the sweep is read
        row-major, the reading a square-per-piece fallback does not depend on.
        """
        rows = self._sweep_rows()
        first = next((tile for row in rows for tile in row if tile is not None), None)
        if first is None:
            return []
        limits = self._subsprite_limits()
        choices: list[tuple[SizeChoice, tuple[int, int]]] = []
        if limits is not None and limits.size:
            small, large = self._subsprite_pair()
            for choice in limits.size:
                if choice == "small":
                    choices.append((choice, (small, small)))
                elif choice == "large":
                    choices.append((choice, (large, large)))
                else:
                    choices.append((choice, (int(choice[0]), int(choice[1]))))
        probe = self._probe_piece(self._stamp_cell(first, BLANK))
        column_major = probe is not None and probe.column_major
        return split_sweep(rows, choices, column_major=column_major)

    def _held_footprint(self) -> frozenset[int]:
        """Every tile the held stamp would spend — what the tile source panel
        rings for it — or nothing with nothing held or nothing to lay."""
        if self._held_tile_id() is None or self._fixed_layout():
            return frozenset()
        if self._held_lays_brush():
            pieces = self._sweep_pieces()
            first = next((piece.first for piece in pieces), None)
            if first is None:
                return frozenset()
            probe = self._probe_piece(self._stamp_cell(first, BLANK))
            return sweep_footprint(
                pieces, column_major=probe is not None and probe.column_major
            )
        piece = self._held_piece()
        return frozenset(piece.tile_indices()) if piece is not None else frozenset()

    def _probe_piece(self, template: Cell) -> Subsprite | None:
        """The piece ``template`` lands as, as the add resolves it.

        Asked the way the ghost is — the add run on a copy of the cells and
        the new piece read back off the frames it builds — because the size
        is in ``flags`` on the format's own terms, a size bit resolves against
        the pair in force (``docs/design/sprite-map.md`` §8.3) and the walk
        the tiles are spent along is the codec's: only the frames say what a
        template spells. Probed at the origin of the first frame that takes
        it, the bank check left out, since a probe asks what the piece *is*
        and the refusal is the landing's; None where no frame takes it or
        under a fixed layout, where a click adds nothing. Cached beside the
        template, the pair and the cell list it was read over, held as the
        ghost's cache holds them, since a sync runs it often.
        """
        doc = self._doc
        if doc is None or self._subsprite_limits() is None or self._fixed_layout():
            return None
        key = (template, self._subsprite_pair())
        cached_key, cached_doc, cached_cells, piece = self._piece_probe
        if cached_key == key and cached_doc is doc and cached_cells is doc.cells:
            return piece
        piece = None
        for frame in range(len(doc.shown_frames)):
            try:
                _cells, (record,), built = self._add_pieces(
                    [(frame, template, 0, 0)], check=False
                )
            except _REFUSALS:
                continue
            place = record_positions(built).get(record)
            if place is not None:
                piece = built[place[0]][place[1]]
            break
        self._piece_probe = (key, doc, doc.cells, piece)
        return piece

    def _held_piece(self) -> Subsprite | None:
        """The piece the held stamp lands as (:meth:`_probe_piece`), or None
        with nothing held, under a swept brush — several pieces, none of them
        this — or where no frame takes it."""
        if self._held_lays_brush():
            return None
        template = self._held_template()
        return None if template is None else self._probe_piece(template)

    def _held_size_choice(self) -> SizeChoice | None:
        """The size the held piece lands at, in the record's terms; None
        where the format fixes it or :meth:`_held_piece` has no piece."""
        limits = self._subsprite_limits()
        if limits is None or not limits.size:
            return None
        piece = self._held_piece()
        return None if piece is None else self._size_choice_of(piece)

    def _add_held_subsprites(self, x: int, y: int, pixel: bool) -> None:
        landing = self._subsprite_landing(x, y, pixel)
        if landing is None:
            self.statusBar().showMessage("No frame here to add a subsprite to.")
            return
        frame, ox, oy = landing
        specs = self._held_specs(frame, ox, oy)
        if not specs:
            self._refuse_stamp()
            return
        before = list(self._picked_records)
        try:
            cells, added, _built = self._add_pieces(specs)
        except _REFUSALS as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        if self._apply_cells(cells, "add subsprite", pick=(before, added)):
            what = "subsprite" if len(added) == 1 else counted(len(added), "subsprite")
            self.statusBar().showMessage(
                f"Added {what} to frame {frame} at ({ox:+d}, {oy:+d})."
            )

    def _on_subsprite_hovered(self, pixel: object) -> None:
        self._subsprite_hover = pixel  # type: ignore[assignment]
        if self._sprite_tool_live():
            self._sync_subsprite_preview()

    def _sync_subsprite_preview(self) -> None:
        """The ghost of what a click would add, at the snapped landing.

        Rendered by **the landing computation itself** — the add run on a copy
        of the cells and the new pieces read back off the frames it builds —
        so the ghost shows the size the codec resolves, the row the stamp
        settles and the slot a full frame refuses, and cannot differ from the
        press. None with nothing held, over a piece (a press there lifts it,
        it does not add), or while a drag is carrying the pick.
        """
        canvas = self._canvas
        doc = self._doc
        hover = self._subsprite_hover
        if (
            not self._sprite_tool_live()
            or hover is None
            or self._subsprite_drag is not None
            # A click adds nothing there, so a ghost would promise a piece.
            or self._fixed_layout()
        ):
            canvas.set_stamp_preview(None)
            return
        ctrl = bool(QApplication.keyboardModifiers() & _CTRL)
        landing = self._subsprite_landing(*hover, ctrl)
        specs = None if landing is None else self._held_specs(*landing)
        if not specs or pipeline.sprite_hit(
            doc, self._registry, self._tilemap_columns(), *hover
        ):
            canvas.set_stamp_preview(None)
            return
        key = (landing, tuple(specs))
        cached_key, cached_doc, cached_cells, shown = self._subsprite_ghost
        if cached_key != key or cached_doc is not doc or cached_cells is not doc.cells:
            shown = self._render_ghost(specs)
            self._subsprite_ghost = (key, doc, doc.cells, shown)
        if shown is None:
            canvas.set_stamp_preview(None)
            return
        image, (bx, by) = shown
        ox, oy = self._slot_origin(self._sprite_sheet(), landing[0])
        canvas.set_stamp_preview(image, at=(ox + bx, oy + by))

    def _render_ghost(
        self, specs: Sequence[tuple[int, Cell, int, int]]
    ) -> tuple[QImage, tuple[int, int]] | None:
        try:
            cells, added, frames = self._add_pieces(specs)
        except _REFUSALS:
            return None
        positions = record_positions(frames)
        pieces = [
            frames[place[0]][place[1]]
            for record in added
            if (place := positions.get(record)) is not None
        ]
        return self._render_pieces(pieces)

    # -- the keys ------------------------------------------------------------
    def _end_nudge_run(self) -> None:
        """Close the current nudge run: the next arrow starts a new undo step."""
        self._nudge_run += 1

    def _subsprite_key(
        self, key, shift: bool, ctrl: bool, *, alt: bool = False
    ) -> bool:  # noqa: ANN001
        """The tool's keys while armed on a sprite; True if consumed.

        Routed from the nav event filter ahead of the transform letters and
        the navigation map — and ahead of its Alt refusal, since Alt+Up/Down
        are the reorder rows' keys here. The arrows nudge only with a pick, so
        with nothing picked they still navigate. Any other key ends a nudge
        run.
        """
        if not self._sprite_tool_live():
            return False
        if key == Qt.Key.Key_Escape and not (shift or ctrl or alt):
            self._end_nudge_run()
            if self._abort_subsprite_drag():
                self._canvas.cancel_drag()
                self._announce_subsprite()
                return True
            return False
        if alt and not ctrl and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self._end_nudge_run()
            self._sync_subsprite_actions()
            up = key == Qt.Key.Key_Up
            if shift:
                action = (
                    self._subsprite_front_action if up else self._subsprite_back_action
                )
            else:
                action = (
                    self._subsprite_forward_action
                    if up
                    else self._subsprite_backward_action
                )
            if action.isEnabled():
                action.trigger()
            elif not (self._picked_subsprites() and self._refuse_fixed()):
                self.statusBar().showMessage(_NOTHING_PICKED)
            return True
        if ctrl and not (shift or alt) and key == Qt.Key.Key_D:
            self._end_nudge_run()
            self._duplicate_subsprites()
            return True
        step = _NUDGE_KEYS.get(key)
        # The tile source sheet keeps its own arrows while it has focus - its
        # pick on the bare ones, its Cols on Shift+Left/Right (_adjust_columns).
        sheet_focused = QApplication.focusWidget() is self._tile_source_panel
        if (
            step is None
            or alt
            or ctrl
            or sheet_focused
            or not self._picked_subsprites()
        ):
            self._end_nudge_run()
            return False
        tile_w, tile_h = self._sprite_tile_size() if shift else (1, 1)
        self._nudge_subsprites(step[0] * tile_w, step[1] * tile_h)
        return True

    def _nudge_subsprites(self, dx: int, dy: int) -> None:
        """Move the pick by ``(dx, dy)`` as one step of the current run.

        Refused **whole** where any piece would leave the range — a nudge is
        one exact step, and a shrunk one would land somewhere the key never
        said (the drag clamps instead, being a gesture toward a point) — and
        where a piece is outside it already, naming that piece.
        """
        drawn = self._picked_subsprites()
        ops = self._sprite_ops()
        if not drawn or ops is None:
            return
        limits, place, _assign = ops
        pieces = [sub for _, sub in drawn]
        try:
            fitted = fit_group_delta(pieces, dx, dy, limits)
        except SpriteEditError as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        if fitted != (dx, dy):
            # Refused whole either way, so neither says "stopped": nothing
            # moved. No room at all is the group already against the edge; some
            # room is a step longer than what is left.
            reach = limits.x_range if dx else limits.y_range
            why = (
                "already at the edge" if fitted == (0, 0) else "the step would leave it"
            )
            self.statusBar().showMessage(f"{_range_text(reach)} - {why}")
            return
        cells = list(self._doc.cells)
        try:
            for record, sub in drawn:
                cells[record] = place(cells[record], x=sub.x + dx, y=sub.y + dy)
        except ValueError as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        picked = list(self._picked_records)
        if self._apply_cells(
            cells, "nudge subsprites", run=self._nudge_run, pick=(picked, picked)
        ):
            self.statusBar().showMessage(
                f"Nudged {counted(len(drawn), 'subsprite')} by ({dx:+d}, {dy:+d})"
            )

    # -- the record ops ------------------------------------------------------
    def _picked_or_refuse(self) -> list[tuple[int, Subsprite]] | None:
        drawn = self._picked_subsprites()
        if not drawn:
            self.statusBar().showMessage(_NOTHING_PICKED)
            return None
        return drawn

    def _copy_subsprites(self) -> bool:
        """The picked records into the cell buffer, their offsets beside it.

        A one-row :class:`CellGrid`, so the cell buffer's readers — Paste's
        enabled state among them — work unchanged; the offsets ride in
        :attr:`_subsprite_clip`, tied to that very buffer. The system clipboard
        gets the buffer's marker alone, no picture of the pieces.
        """
        drawn = self._picked_or_refuse()
        if drawn is None:
            return False
        doc = self._doc
        buffer = CellGrid.from_cells(
            len(drawn), 1, [doc.cells[record] for record, _ in drawn]
        )
        self._fill_cell_clipboard(buffer)
        self._subsprite_clip = (buffer, tuple((sub.x, sub.y) for _, sub in drawn))
        self._sync_edit_actions()
        self.statusBar().showMessage(f"Copied {counted(len(drawn), 'subsprite')}.")
        return True

    def _cut_subsprites(self) -> None:
        # Refused before the copy: a cut that filled the buffer and then
        # removed nothing would be a Copy wearing the wrong message.
        if self._refuse_fixed():
            return
        if self._copy_subsprites():
            self._clear_subsprites("cut subsprites")

    def _clear_subsprites(self, text: str = "clear subsprites") -> None:
        """Remove the picked pieces, on the format's terms (§8.4).

        Under ``slots`` that is the drawn bit off and the pick **stays** on
        the records, so the property row's Drawn box can put them back; under
        the inserting kinds the cells go and every later record renumbers, so
        the pick goes with them.
        """
        drawn = self._picked_or_refuse()
        ops = self._sprite_ops() if drawn is not None else None
        if drawn is None or ops is None:
            return
        limits, place, assign = ops
        doc = self._doc
        records = [record for record, _ in drawn]
        before = list(self._picked_records)
        try:
            cells = remove_subsprites(
                list(doc.cells),
                doc.sprite_frames or [],
                limits,
                records,
                place=place,
                assign=assign,
            )
        except _REFUSALS as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        slots = limits.structure == "slots"
        if self._apply_cells(cells, text, pick=(before, before if slots else [])):
            verb = "Cut" if text.startswith("cut") else "Removed"
            self.statusBar().showMessage(
                f"{verb} {counted(len(records), 'subsprite')}."
            )

    def _paste_subsprites(self) -> None:
        """Add the buffered records, at their copied offsets, as new pieces.

        Into the primary picked piece's frame — the selection's frame, as a
        grid paste lands at the selection — else the frame under the pointer,
        else frame 0. A buffer some other copy filled carries no offsets, so
        its records are laid along a row from the origin.
        """
        copied = self._live_cell_clipboard()
        doc = self._doc
        if copied is None or not len(copied) or doc is None:
            return
        records = [
            copied.get(x, y) for y in range(copied.height) for x in range(copied.width)
        ]
        clip = self._subsprite_clip
        if clip is not None and clip[0] is copied:
            offsets = list(clip[1])
        else:
            tile_w, _ = self._sprite_tile_size()
            offsets = [(at * tile_w, 0) for at in range(len(records))]
        frame = self._paste_frame()
        specs = [
            (frame, cell, x, y) for cell, (x, y) in zip(records, offsets, strict=True)
        ]
        before = list(self._picked_records)
        try:
            cells, added, _built = self._add_pieces(specs)
        except _REFUSALS as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        if self._apply_cells(cells, "paste subsprites", pick=(before, added)):
            self.statusBar().showMessage(
                f"Pasted {counted(len(added), 'subsprite')} into frame {frame}."
            )

    def _paste_frame(self) -> int:
        pick = self._picked_subsprite
        if pick is not None:
            return pick[0]
        sheet, hover = self._sprite_sheet(), self._subsprite_hover
        if sheet is not None and hover is not None:
            at = self._frame_slot_at(sheet, *hover)
            if at is not None:
                return at
        return 0

    def _duplicate_subsprites(self) -> None:
        """Ctrl+D: the pick copied one tile along each way, the copies picked.

        The offset is shrunk as a group where the pick sits at the range's
        edge, the drag's rule, so a duplicate is never refused for where the
        originals are — at worst the copies land on them. A pick with a piece
        already outside the range is refused, with that piece named.
        """
        if not self._sprite_tool_live():
            return
        drawn = self._picked_or_refuse()
        limits = self._subsprite_limits()
        if drawn is None or limits is None:
            return
        tile_w, tile_h = self._sprite_tile_size()
        try:
            dx, dy = fit_group_delta([sub for _, sub in drawn], tile_w, tile_h, limits)
        except SpriteEditError as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        positions = self._record_positions()
        doc = self._doc
        specs = [
            (positions[record][0], doc.cells[record], sub.x + dx, sub.y + dy)
            for record, sub in drawn
        ]
        before = list(self._picked_records)
        try:
            cells, added, _built = self._add_pieces(specs)
        except _REFUSALS as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        if self._apply_cells(cells, "duplicate subsprites", pick=(before, added)):
            self.statusBar().showMessage(
                f"Duplicated {counted(len(added), 'subsprite')} at ({dx:+d}, {dy:+d})."
            )

    def _reorder_subsprite(self, where: str) -> None:
        """Move the primary picked piece forward, back, to the front or back.

        Position 0 is the front — draw order is file order — so *forward* is a
        step toward 0. The pick follows the piece to its new record, which
        :func:`~celpix.core.sprite_edit.reorder_subsprite` makes the ``to``-th
        lowest of the frame's records; the rest of a several-piece pick is
        dropped, since the permutation renumbers their records too.
        """
        if not self._sprite_tool_live():
            return
        drawn = self._picked_or_refuse()
        # Ahead of the "already at the front" answer, which would read as if
        # the order could move.
        if drawn is None or self._refuse_fixed():
            return
        ops = self._sprite_ops()
        if ops is None:
            return
        limits, _place, assign = ops
        doc = self._doc
        primary = self._picked_records[-1]
        frames = doc.sprite_frames or []
        place = record_positions(frames).get(primary)
        if place is None:
            self.statusBar().showMessage(_NOTHING_PICKED)
            return
        number, position = place
        order = sorted(sub.record for sub in frames[number] if sub.record is not None)
        to = {
            "forward": position - 1,
            "backward": position + 1,
            "front": 0,
            "back": len(order) - 1,
        }[where]
        to = max(0, min(to, len(order) - 1))
        if to == position:
            end = "front" if to == 0 else "back"
            self.statusBar().showMessage(
                f"Subsprite {position} is already at the {end} of frame {number}."
            )
            return
        before = list(self._picked_records)
        try:
            cells = reorder_subsprite(
                list(doc.cells), frames, limits, primary, to, assign=assign
            )
        except _REFUSALS as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        if self._apply_cells(cells, "reorder subsprites", pick=(before, [order[to]])):
            self.statusBar().showMessage(
                f"Subsprite {position} of frame {number} is now {to} of {len(order)}"
                f"{' (front)' if to == 0 else ''}."
            )

    def _mirror_about_origin(self, *, horizontal: bool) -> None:
        """Turn the picked pieces around about the frame's origin.

        Each piece's flip bit toggled through the codec and its position
        reflected as one picture, ``x' = -x - w`` with ``w`` the piece's own
        width (:func:`~celpix.core.sprite_edit.reflect_group` with pivot 0) —
        a different pivot from the Block flip's, which mirrors the pick about
        its own box, and so a different action.
        """
        if not self._sprite_tool_live():
            return
        drawn = self._picked_or_refuse()
        # reflect_group takes no limits, so the kind is asked here: a mirror
        # is a move, and a fixed layout has no offset to write it into.
        if drawn is None or self._refuse_fixed():
            return
        ops = self._sprite_ops()
        found = self._tilemap_engine()
        if drawn is None or ops is None or found is None:
            return
        limits, place, _assign = ops
        engine, preset = found
        op = CellOp.FLIP_H if horizontal else CellOp.FLIP_V
        flip = getattr(engine, "transform_cell", None)
        if flip is None or flip(Cell(), op, preset.params) is None:
            self.statusBar().showMessage(
                f"This format's pieces have no {op.label} bit."
            )
            return
        tile_w, tile_h = self._sprite_tile_size()
        moved = reflect_group(
            [sub for _, sub in drawn], tile_w, tile_h, horizontal=horizontal, pivot=0
        )
        reach = limits.x_range if horizontal else limits.y_range
        axis = 0 if horizontal else 1
        if any(spot[axis] not in reach for spot in moved):
            self.statusBar().showMessage(
                f"{_range_text(reach)} - a mirrored piece would leave it"
            )
            return
        cells = list(self._doc.cells)
        try:
            for (record, _sub), (x, y) in zip(drawn, moved, strict=True):
                cells[record] = place(flip(cells[record], op, preset.params), x=x, y=y)
        except ValueError as exc:
            self.statusBar().showMessage(self._refusal_text(exc))
            return
        picked = list(self._picked_records)
        if self._apply_cells(cells, "mirror subsprites", pick=(picked, picked)):
            rule = "x' = -x - w" if horizontal else "y' = -y - h"
            way = "horizontally" if horizontal else "vertically"
            self.statusBar().showMessage(
                f"Mirrored {counted(len(drawn), 'subsprite')} {way} about the "
                f"origin ({rule})."
            )


def _range_text(reach: range) -> str:
    return f"Offsets here run {range_text(reach)}"
