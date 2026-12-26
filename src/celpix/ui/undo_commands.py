"""Undo commands for the main window's editing surfaces.

Undo/redo is built on Qt's ``QUndoStack``/``QUndoCommand`` — a deliberate
exception to the Qt-free-model rule (``docs/design/undo-redo.md``): history is
per-launch UI session state, and Qt's stack provides menu actions, merging and
obsolete-command handling for free while ``core``/``pipeline``/``project``
stay Qt-free.

One **unified session stack** holds every command in chronological order —
structural files-pane operations, per-document config changes, view moves,
and pixel/color edits — so a single Ctrl+Z always reverts the most recent
action regardless of which surface made it. Two consequences shape the
classes here:

- **A step returns to the view it was made from**, whatever entry owns the
  data it changed: each document-scoped command records the entry on screen
  when it is built and re-activates it before applying, so undoing a change
  made elsewhere first switches back to where the user was working. The two
  *editing* commands carry the tile/pixel edit mode alongside it
  (``_ensure_edit_context``): the same bytes are edited from either mode, and
  a step reverts where it was made.
- **Entry lifecycle is itself on the stack** (`AddEntryCommand` /
  `RemoveEntriesCommand`, which keep the removed `Entry` *objects*), so a
  command can never reference an entry that chronology hasn't restored yet.
  The one lifecycle change outside the stack — loading a project — clears it.

Commands are thin: each captures only the before/after of what one gesture
touched and delegates all application to a ``MainWindow`` ``_apply_*`` helper,
called inside the window's re-entrancy guard so an apply can never push a
second command. ``QUndoStack.push()`` invokes ``redo()`` immediately — push
sites therefore capture state *before* mutating and let the first ``redo()``
do the work.

That shape is :class:`_StateCommand`, and most commands here are one line of it:
a subclass says how far it has to reach (:class:`_CurrentEntryCommand`,
:class:`_InPlaceCommand`, :class:`_EditModeCommand`) and what applying one half
of its pair means. The exceptions are written out, and are the ones whose two
directions are genuinely different operations rather than one over a pair —
adding versus removing an entry, and the color edit, which merges.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import QRect
from PySide6.QtGui import QUndoCommand

from celpix.core.context import PipelineContext
from celpix.core.document import Document
from celpix.core.font import Glyph
from celpix.core.palette import Palette
from celpix.core.paletteregions import PaletteRegions
from celpix.core.tilerearrangement import TileRearrangement
from celpix.pipeline import pipeline
from celpix.pipeline.pathway import PathwayConfig
from celpix.project.workspace import (
    Entry,
    PaletteMode,
    PaletteSource,
    SliceParams,
    TileSource,
)
from celpix.ui.composite_dialog import CompositeParams
from celpix.ui.container_dialog import ContainerEdit

if TYPE_CHECKING:
    from collections.abc import Sequence

    from celpix.core.document import ViewOptions
    from celpix.core.sprite import FrameLayout
    from celpix.project.workspace import EntrySession, FolderSnapshot
    from celpix.ui.main_window import MainWindow

# QUndoStack only attempts mergeWith on commands whose id() match (and -1
# never merges); any other command landing in between breaks the chain.
OFFSET_MOVE_ID = 1
COLOR_EDIT_ID = 2
TILEMAP_CELLS_ID = 3
VIEW_AXIS_ID = 4
ARRANGEMENT_ID = 5
FRAME_ID = 6


@dataclass(frozen=True)
class PaletteState:
    """Snapshot of a document's palette pathway plus its UI selectors.

    Palettes are small (≤512 entries), so snapshotting the loaded colors is
    cheap and makes undo exact — no fallible re-load from disk. The
    :class:`Palette` is held by reference, which is safe because color edits
    never mutate in place: :meth:`~celpix.core.palette.Palette.with_color`
    returns a new palette and the window swaps it in, leaving every captured
    snapshot intact.
    """

    preset_id: str
    mode: PaletteMode
    palette: Palette
    config: PathwayConfig
    ctx: PipelineContext
    # The bytes the palette was read from — the splice base a save needs (see
    # Document.palette_base_bytes). Carried through undo so reverting a palette
    # change restores the right base, not just the right colors.
    base_bytes: bytes = b""
    edits: frozenset[int] = frozenset()
    # The view's Palette Row. A shorter palette clamps it on the way in, so a
    # before state that did not carry it would undo the colors and leave the row
    # wherever the clamp pulled it. None lands no row and lets the clamp decide,
    # which is all a forward state needs: the same palette clamps the same way.
    palette_row: int | None = None
    # ENTRY mode's source: the entry whose bytes these colours were decoded from
    # (:attr:`~celpix.project.workspace.Entry.palette_entry`). Carried here for
    # the reason ``base_bytes`` is — the config names the offset and holds the
    # bytes, but a pathway config has nowhere to put an *entry*, so undoing a
    # re-pick would leave the binding on whichever source was chosen last.
    source_entry: Entry | None = None
    # The format ``preset_id`` stood in for when this was captured, or empty. A
    # step back lands that one where it has since been installed.
    stands_for: str = ""


class _StateCommand(QUndoCommand):
    """One entry's state moving between a captured ``before`` and ``after``.

    The shape almost every command here has: hold the pair, and in each direction
    hand the right half to one ``MainWindow`` ``_apply_*`` helper inside the
    window's re-entrancy guard. Stating it once is what keeps the two invariants
    from having to be re-remembered per command — the guard must wrap the apply
    (or an apply could push a second command), and a document-scoped change must
    reach the view it was made from before it lands.

    That view is ``_made_in``, the entry on screen when the command is built:
    construction and push are one gesture, so it is where the user was working.
    ``entry`` is whose data the step changes, which is usually the same entry
    and is not when the edit is made *through* one view onto another's data.

    Subclasses supply :meth:`_apply`, and pick their reach by subclassing
    :class:`_CurrentEntryCommand` or :class:`_InPlaceCommand` rather than by
    overriding :meth:`_reach` directly. Commands whose two directions are not the
    same operation over a pair — adding versus removing an entry — are not this
    shape and stay written out.
    """

    def __init__(
        self, window: MainWindow, entry: Entry | None, text: str, before, after
    ) -> None:
        super().__init__(text)
        self._window = window
        self._entry = entry
        self._made_in: Entry | None = window._workspace.current
        self._before = before
        self._after = after

    def redo(self) -> None:
        self._run(self._after)

    def undo(self) -> None:
        self._run(self._before)

    def _run(self, state) -> None:
        with self._window._undo_apply():
            if self._reach():
                self._apply(state)

    def _reach(self) -> bool:
        """Put the window where this command's change belongs; False to skip."""
        raise NotImplementedError

    def _apply(self, state) -> None:
        """Land ``state`` — one direction of this command, on the window."""
        raise NotImplementedError


class _CurrentEntryCommand(_StateCommand):
    """A change made in a view: undo returns to that view first.

    The unified stack is chronological across entries, so a step made in another
    entry has to switch the view back before it can be reverted where it happened
    (``docs/design/undo-redo.md`` §2). Where it happened is the view it was made
    from (``_made_in``), not the entry owning the data — the two differ for the
    font alphabet, edited from a fontmap and owned by its font — and the owner is
    the fallback only when that view is gone (:meth:`MainWindow._return_to`).

    Most applies here act on the document on screen, which is sound only because
    their push sites build them for the current entry, so the view reached *is*
    the entry changed. A subclass whose ``_made_in`` can differ from ``_entry``
    has to address ``_entry`` explicitly in its apply.
    """

    _entry: Entry  # a reaching command always has one

    def _reach(self) -> bool:
        return self._window._return_to(self._made_in, self._entry)


class _InPlaceCommand(_StateCommand):
    """A change visible wherever you are, so the view never moves for it.

    A rename, a reorder, a slice re-pointed: the files pane is where it shows, and
    yanking the view to the affected entry would be a surprise rather than the
    context the change needs.
    """

    _entry: Entry  # every in-place change is to an entry, though none is reached

    def _reach(self) -> bool:
        return True


class _ProjectCommand(_StateCommand):
    """A change to the **project** rather than to any one entry.

    The two settings a ``.celpix`` file holds above its entries — which pixel
    codecs the dropdown lists, and the shape one pixel is drawn at — belong to
    the workspace, so there is no entry to carry and none to reach: they are
    visible from wherever you are, exactly as a rename is. That is why this
    hangs off :class:`_StateCommand` directly rather than off
    :class:`_InPlaceCommand`, which reaches nothing either but does have an
    entry to not reach.
    """

    def __init__(self, window: MainWindow, text: str, before, after) -> None:
        super().__init__(window, None, text, before, after)

    def _reach(self) -> bool:
        return True


class _EditModeCommand(_StateCommand):
    """A change made *in* an editing mode, reverted where it was made.

    The same bytes are edited from tile mode and from pixel mode, so a step that
    came back in the other one would land a marquee on a document not in pixel
    mode, or a tile edit with the pixel tools armed. The mode therefore travels
    with the command alongside the entry, and reaching the change means restoring
    both.

    ``through`` is the view the change was made from — ``_made_in`` unless the
    push site names another — split from the entry that owns the bytes, which are
    usually one and are not when a pixel edit is made through a **tilemap**: the
    gesture happens on the map, the bytes belong to the tile bank it is bound to
    (``docs/design/tilemap-entry.md`` §8.1). Reaching the bank would take the view
    off the picture the stroke was drawn on, and reverting the stroke somewhere it
    cannot be seen is the thing this class exists to prevent.
    """

    _entry: Entry  # a reaching command always has one

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        before,
        after,
        *,
        through: Entry | None = None,
    ) -> None:
        super().__init__(window, entry, text, before, after)
        self._mode = window._edit_mode
        if through is None:
            through = self._made_in if self._made_in is not None else entry
        self._through = through

    def _reach(self) -> bool:
        return self._window._ensure_edit_context(self._through, self._mode)


class _MergingStateCommand(_CurrentEntryCommand):
    """A step a run of the same gesture merges into, and that a run home dissolves.

    The view moves — an offset, an axis spin, an arrangement control — are made
    in runs: a held key, a spin stepped up in ones. Each run is one step, so a
    later command of the same kind takes the earlier one's place as its
    ``after``; and a run that walks back to where it started has changed
    nothing, so it drops out of the history rather than leaving an empty step.

    The **same entry** check is load-bearing on the unified stack: moves in entry
    A and entry B can sit adjacent and must stay separate steps. A subclass
    narrows the run further with :meth:`_merge_key` (which control moved) and
    widens what counts as "back at the start" with :meth:`_is_empty`. Qt only
    offers a merge between two commands of one :meth:`id`, which each subclass
    gives.
    """

    def _merge_key(self) -> object:
        """What else, beyond the entry, a run must share to be one step."""
        return None

    def _is_empty(self) -> bool:
        """Whether the merged run has come back to where it started."""
        return self._after == self._before

    def mergeWith(self, other: QUndoCommand) -> bool:  # noqa: D102 — Qt override
        if (
            not isinstance(other, type(self))
            or other._entry is not self._entry
            or other._merge_key() != self._merge_key()
        ):
            return False
        self._after = other._after
        if self._is_empty():
            self.setObsolete(True)
        return True


class OffsetMoveCommand(_MergingStateCommand):
    """One view-position move; consecutive moves in the same entry merge."""

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        *,
        before: tuple[int, int],  # (offset, nudge)
        after: tuple[int, int],
    ) -> None:
        super().__init__(window, entry, "move view", before, after)

    def id(self) -> int:
        return OFFSET_MOVE_ID

    def _apply(self, state: tuple[int, int]) -> None:
        self._window._apply_offset(*state)


@dataclass(frozen=True)
class ViewAxisState:
    """Where the three view axes stand, plus the window they frame.

    The axes are Cols, Rows and Palette Row. The **position** rides along
    because changing an axis re-clamps it: a wider window has fewer pages, so
    the origin is pulled back to the last one and restoring the narrow Cols on
    its own would leave the view somewhere the user never was. Carrying it
    costs two ints and makes the revert the picture they had.
    """

    columns: int
    rows: int
    palette_row: int
    tile_offset: int
    byte_nudge: int


class ViewAxisCommand(_MergingStateCommand):
    """One move of a view axis spin - Cols, Rows or Palette Row.

    Sibling of :class:`OffsetMoveCommand`: these change how the bytes are laid
    out and which palette row they are drawn through, never what they are, so
    this **stamps no revision** and undoing it leaves the document exactly as
    dirty - or as clean - as it was. It is on the stack because all three are
    written to the project file, and a setting a save records is one a user can
    lose by nudging it.

    Merging is per **axis** as well as per entry: a held Shift+Right walks Cols
    up in one step, while a Cols move followed by a Rows move stays two, since
    they are answers to different questions. A run that walks back to its start
    dissolves, exactly as a nav run does.

    All three axes travel in every state even though one gesture moves one of
    them, because they do not settle independently: a shorter palette clamps
    Palette Row, a wider window clamps the origin, and a snapshot of the lot is
    what makes either direction land the view whole rather than in pieces.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        axis: str,
        *,
        before: ViewAxisState,
        after: ViewAxisState,
    ) -> None:
        super().__init__(window, entry, f"set {axis}", before, after)
        self._axis = axis

    def id(self) -> int:
        return VIEW_AXIS_ID

    def _merge_key(self) -> object:
        return self._axis

    def _apply(self, state: ViewAxisState) -> None:
        self._window._apply_view_axes(state)


class FrameCommand(_MergingStateCommand):
    """One move of a sprite map's Frame bar — a size spin or an alignment pick.

    :class:`ViewAxisCommand`'s sibling for the frame box: display state the
    project file keeps per entry, moving where each frame's picture is cut and
    never a record, so it **stamps no revision**. Merging is per **control**, as
    the axes merge per axis: a spin stepped up in ones is one step, and a width
    followed by an alignment is two answers. The whole layout travels in each
    state so either direction lands the box whole.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        control: str,
        *,
        before: FrameLayout,
        after: FrameLayout,
    ) -> None:
        super().__init__(window, entry, f"set frame {control}", before, after)
        self._control = control

    def id(self) -> int:
        return FRAME_ID

    def _merge_key(self) -> object:
        return self._control

    def _apply(self, state: FrameLayout) -> None:
        self._window._apply_frame(state)


@dataclass(frozen=True)
class ArrangementState:
    """The whole arrangement, as one value: where the tiles are read from.

    Five fields the project file keeps, and they are one answer rather than
    five — a Pattern preset moves four of them at once and clears the fifth, so
    a per-field command could not describe a single pick. ``columns`` and
    ``columns_before_bitmap`` ride along because a bitmap width **takes Cols
    over** while it spans the codec's tiles
    (:meth:`~...arrangement.ArrangementMixin._settle_bitmap_width_and_columns`):
    restoring the width without the count it displaced would hand Cols back a
    number derived from a bitmap nobody is reading any more.

    ``byte_position`` is the anchor a re-cut lands on. Only a change to
    :attr:`effective_width` needs one — that is the one thing here that moves
    the codec's *tile size*, so a tile index stops meaning the same bytes — and
    it is carried on every state all the same, since which of two adjacent
    states re-cuts is the pair's question and not either half's.

    ``pattern`` is the Pattern picker's own selection: a preset, or the string
    ``"custom"``. The project file does not keep it — a session restore derives
    it back from the four axes — but the step does, because a **deliberate**
    Custom on values that already match a preset is a real choice (it is how the
    controls unlock) and deriving would undo it.

    Neither of those two is compared: a Pattern picked on the values it already
    had moves nothing the file records, so it unlocks the controls without
    costing a step. The anchor is a position rather than a setting, but a merged
    run is only empty if it is back where it started as well
    (:meth:`ArrangementCommand.mergeWith` checks it), since a re-cut along the
    way can have clamped the view.
    """

    block_columns: int
    block_rows: int
    block_order: str
    two_dimensional: bool
    bitmap_width: int
    columns: int
    columns_before_bitmap: int | None
    byte_position: int = field(compare=False, default=0)
    pattern: object = field(compare=False, default="custom")

    @property
    def effective_width(self) -> int:
        """The width actually in force: a bitmap width means nothing without 2D."""
        return self.bitmap_width if self.two_dimensional else 0


class ArrangementCommand(_MergingStateCommand):
    """One move of the arrangement bar — Pattern, Block W x H, Order, 2D, width.

    Display placement, so like :class:`ViewAxisCommand` it **stamps no
    revision**: an arrangement says which byte each tile is read from, never
    what the bytes are. It is on the stack because all five fields are written
    to the project file, and because a **Pattern** pick is the most destructive
    gesture on the bar — it fills four controls and clears the bitmap width in
    one go, and nothing on screen afterwards says what was there before.

    ``field`` names the control that moved. It is both the command's text and
    its merge key, so stepping the width up in ones is one step while a width
    followed by an Order change stays two — the same rule the view axes use.

    A change to :attr:`ArrangementState.effective_width` re-cuts the codec's
    tile geometry, so that pair applies down the re-interpretation path a format
    switch takes rather than by repainting — as does a pair whose byte positions
    differ, since that path is the one that lands a position. Which pair it is
    cannot be read off one half, so the command answers it and the apply is
    told.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        field: str,
        *,
        before: ArrangementState,
        after: ArrangementState,
    ) -> None:
        super().__init__(window, entry, f"set {field}", before, after)
        self._field = field

    def id(self) -> int:
        return ARRANGEMENT_ID

    def _merge_key(self) -> object:
        return self._field

    def _is_empty(self) -> bool:
        # The anchor too, though the state's equality skips it: a re-cut can
        # clamp the view on its way, and a run that walks the fields home after
        # one has still moved the view - dissolving it would strand it there
        # with no step to take it back.
        return (
            self._after == self._before
            and self._after.byte_position == self._before.byte_position
        )

    def _recuts(self) -> bool:
        # The anchor too: a run kept alive by it alone (:meth:`_is_empty`) has
        # nothing else to move, and only the re-cut path lands a byte position
        # — a repaint would leave the view where the clamp put it.
        return (
            self._before.effective_width != self._after.effective_width
            or self._before.byte_position != self._after.byte_position
        )

    def _apply(self, state: ArrangementState) -> None:
        self._window._apply_arrangement(state, recut=self._recuts())


class PreviewCompressionCommand(_CurrentEntryCommand):
    """One move of the compression-preview picker, as before/after plugin ids.

    The main view stays raw whatever this says — the chosen Decompress plugin
    runs over the window and shows in the floating overlay — so no byte moves
    and no revision is stamped. It is a step because the pick is kept in the
    entry's ``session`` and written to the project file: which scheme a region
    is *believed* to be in is a finding about the file, not a glance at it.
    """

    def _apply(self, state: str) -> None:
        self._window._apply_preview_compression(state)


class PaletteViewFormatCommand(_CurrentEntryCommand):
    """One move of the palette-format picker that stands in for the compression
    one while the bytes are read as palette swatches, as before/after preset ids.

    Kept in the entry's ``session`` and written to the project file like the
    compression pick — which color format a table is in is a finding about the
    file. Unlike that pick it changes what is drawn: the format decides how many
    bytes an entry is, so the apply reinterprets the loaded bytes in place, the
    way a pixel-preset switch does, and the push site validates the read first.
    """

    def _apply(self, state: str) -> None:
        self._window._apply_palette_view_format(state)


class ViewToggleCommand(_CurrentEntryCommand):
    """One of the entry's view switches — Show Rearranged, All Frames, Origin,
    Transparent 0.

    Four boxes with one shape: a bool on ``ViewOptions`` that the project file
    keeps per entry, changing what is laid out or how an index is colored
    without re-reading anything. ``field`` names the ``ViewOptions`` field each
    drives, and writing it on the reached entry's ``doc.view`` is the whole of
    applying one; the refresh that follows re-syncs the box itself, since every
    one of them is filled from the render cycle.

    They stamp no revision, and they do not merge: checking a box is a
    deliberate answer, and two of them in a row are two answers rather than a run.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        field: str,
        text: str,
        *,
        before: bool,
        after: bool,
    ) -> None:
        super().__init__(window, entry, text, before, after)
        self._field = field

    def _apply(self, state: bool) -> None:
        self._window._apply_view_toggle(self._field, state)


class PixelFilterCommand(_ProjectCommand):
    """One edit of the pixel-format filter, as before/after hidden-id sets.

    Project state, and a **list the dropdown is read through** rather than
    anything on screen, so undoing it changes no picture — which is exactly why
    it needs a step: a filter popup can hide thirty formats in one gesture and
    leave nothing behind saying which.

    Whole sets rather than a delta, on :class:`PaletteRegionsCommand`'s rule:
    the hidden ids are a handful, so a snapshot is cheap and cannot drift the
    way replaying a sequence of checks could. Unchecking the format **in
    force** switches the view as well, which is its own `PixelConfigCommand` — the two
    are pushed under a macro so one Ctrl+Z takes back the whole gesture.
    """

    def _apply(self, state: frozenset[str]) -> None:
        self._window._apply_pixel_filter_set(set(state))


class PixelAspectCommand(_ProjectCommand):
    """One answer to View > Pixel Aspect, as before/after ratios.

    ``None`` is a state of its own and not a synonym for square: it is the
    project still *asking*, which is what leaves a container free to answer on
    the next load (``ViewOptions`` and ``Workspace.pixel_aspect``). So undo
    hands back the open question rather than a 1:1 that would close it.
    """

    def _apply(self, state: tuple[int, int] | None) -> None:
        self._window._apply_pixel_aspect(state)


class TileRearrangementCommand(_CurrentEntryCommand):
    """One rearrangement of tile *display* positions, as before/after maps.

    A rearrangement moves nothing in the file (see
    :mod:`celpix.ui.main_window.rearrange`), so unlike an edit this command has
    no bytes and stamps no revision: undoing it leaves the document exactly as
    dirty — or as clean — as it was. It is on the undo stack all the same,
    because a drag is an interaction the user will expect Ctrl+Z to take back,
    and a mis-drop is easy to make and tedious to reverse by hand.

    The maps are whole values rather than a delta: they hold only the tiles that
    moved, so a snapshot is small however large the file, and restoring one
    cannot drift the way replaying a sequence of swaps could.
    """

    def _apply(self, state: TileRearrangement) -> None:
        self._window._set_tile_rearrangement(state)


class TilemapCellsCommand(_CurrentEntryCommand):
    """One edit to a tilemap's cells, as before/after lists.

    Unlike :class:`TileRearrangementCommand` this **is** an edit — the cells are
    the entry's own data and a save writes them — so it stamps a revision on the
    data pathway in each direction, and an undo back to what was written reads
    clean again.

    Whole lists rather than a delta, for the reason the rearrangement gives: a
    map is a few thousand frozen cells, so a snapshot costs less than the
    bookkeeping a delta would need, and restoring one cannot drift the way
    replaying a sequence of per-cell writes could.

    ``run`` is what lets **typing** land here without flooding the stack. Every
    gesture that edits cells once — a paste, a flip, a stamp — leaves it None and
    never merges; the text window instead stamps a run number on each keystroke's
    command and bumps it when the run ends (a click, an arrow key, a command
    button, focus leaving), so a typed word collapses into one step and the thing
    that ended it is the thing that ends the step. The palette grid's row scrub
    over a selection runs the same way. A run is any value compared by equality;
    the grid's are fresh ``object()`` tokens, so they can never equal a number
    another gesture's counter reaches.

    ``caret`` comes from the text window too, and is the position in the string
    each half of the step leaves the caret at. A text edit is made at a place as
    much as it is made to a string, so the place comes back with it — which is
    also what makes a keystroke that changes no cell a step worth having: the
    letter already there, typed over itself, moves the caret and nothing else,
    and the user has still done something Ctrl+Z should answer. Such a step
    leaves the **revision** alone, so a file whose bytes did not move does not
    start reading dirty over a caret.

    A map carved out of a file is a **slice**, and its cells are bytes of that
    file's region: the edit is folded into the parent's buffer as it lands, so
    the file carries the unsaved state too. Its revision rides in each half of
    the state beside the map's own, exactly as :class:`PixelEditCommand` carries
    its owners', so an undo hands the file back the state it was in before.

    ``pick`` is a sprite map's, and the caret's counterpart there: the picked
    records each half of the step leaves picked, so an undo of a move puts the
    outline back on the piece it moved (``docs/design/sprite-map.md`` §11).

    It **reaches** its map like every document-scoped command. The cells are a
    picture as much as they are bytes, and a step landed on a map nobody is
    looking at changes something the user cannot see — while the caret and the
    pick it carries have nowhere to go but the window showing that map.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        before: list,
        after: list,
        *,
        run: object | None = None,
        caret: tuple[int, int] | None = None,
        pick: tuple[Sequence[int], Sequence[int]] | None = None,
    ) -> None:
        # The state is the cells *paired with* the data-pathway revision they leave
        # the entry at, so an undo hands back the exact unsaved-state it had before,
        # and with the text caret that belongs to that side of the edit — then the
        # other entries the edit lands in (a slice's parent file) with theirs, and
        # last the sprite pick that side leaves (None: the step carries none).
        owners = window._pixel_edit_owners(entry, [])
        moved = after != before
        after_revision = (
            window._workspace.next_revision() if moved else entry.pixel_revision
        )
        super().__init__(
            window,
            entry,
            text,
            (
                before,
                entry.pixel_revision,
                caret[0] if caret else None,
                tuple((owner, owner.pixel_revision) for owner in owners),
                tuple(pick[0]) if pick else None,
            ),
            (
                after,
                after_revision,
                caret[1] if caret else None,
                tuple(
                    (owner, after_revision if moved else owner.pixel_revision)
                    for owner in owners
                ),
                tuple(pick[1]) if pick else None,
            ),
        )
        self._merge_run = run

    def id(self) -> int:
        # -1 is QUndoStack's "never merge", which is what every non-typing cell
        # edit wants: two pastes in a row are two things the user did.
        return TILEMAP_CELLS_ID if self._merge_run is not None else -1

    def mergeWith(self, other: QUndoCommand) -> bool:
        if (
            not isinstance(other, TilemapCellsCommand)
            or other._entry is not self._entry
            or other._merge_run != self._merge_run
        ):
            return False
        # other's redo has already run, so its half of the pair is the live state.
        self._after = other._after
        if self._after[0] == self._before[0]:
            # Back on the cells it started from, so back on the revision too: the
            # last keystroke stamped a fresh one, and keeping it would have the
            # row read dirty over bytes that are exactly what they were — the
            # same rule a single caret-only keystroke follows in ``__init__``.
            self._after = (
                self._after[0],
                self._before[1],
                self._after[2],
                self._before[3],
                self._after[4],
            )
            self._window._workspace.set_pixel_revision(self._entry, self._before[1])
            for owner, revision in self._before[3]:
                self._window._workspace.set_pixel_revision(owner, revision)
            if self._after[2] == self._before[2]:
                # ...and to the caret it started at: the step is empty, so it is
                # dropped. A run that ended somewhere else in the string is kept:
                # the caret is part of what an undo restores.
                self.setObsolete(True)
        return True

    def _apply(
        self,
        state: tuple[
            list,
            int,
            int | None,
            tuple[tuple[Entry, int], ...],
            tuple[int, ...] | None,
        ],
    ) -> None:
        cells, revision, caret, owners, pick = state
        self._window._set_cells(self._entry, cells, revision, owners)
        self._window._restore_text_caret(self._entry, caret)
        if pick is not None:
            self._window._restore_record_pick(self._entry, pick)


@dataclass(frozen=True)
class TilemapBindingState:
    """What a tilemap entry draws from, and how its cells are read.

    The whole of the binding bar's answer travels as one value — the tile
    source, the cell format and the sprite size pair — because they are one kind
    of thing: project state no file records, set on one bar and remembered per
    entry (``docs/design/tilemap-entry.md`` §3, §7). A gesture moves exactly one
    of them, so a snapshot is three fields where two are unchanged, which is
    cheaper than three command classes and cannot get out of step with itself.

    The palette row base is **not** here: it is a fact about how a named row meets
    the palette that got loaded, which a tile bank has as much as a map, so it
    travels on its own (:class:`PaletteRowBaseCommand`) and is set from the
    palette panel rather than this bar.

    The three palette fields ride along because **binding seeds a palette**
    (:meth:`~celpix.ui.main_window.tilemap_bar.TilemapBarMixin._seeded_palette`):
    a map still on the default palette adopts its source's colours the first
    time it is pointed at one, so a step that put the binding back and left
    those colours would be half a revert. They are plain data — a mode, a preset
    id and the pending source a load consumes — rather than the loaded palette a
    :class:`PaletteState` carries, because at the moment this is captured the
    seed has not been read yet.
    """

    tile_source: TileSource | None = None
    preset_id: str | None = None
    size_pair: tuple[int, int] | None = None
    palette_mode: PaletteMode = PaletteMode.DEFAULT
    palette_preset_id: str = ""
    pending_palette: PaletteSource | None = None
    #: **Use as Font** rides along for one direction only: a cell format that
    #: makes the entry a fontmap takes the checkbox off it, since a map cannot be the
    #: font a map reads through (:attr:`~celpix.project.workspace.Entry.
    #: is_font_sheet`). Carried here so an undo puts back the declaration the
    #: switch cleared, in the same step that puts back the format.
    use_as_font: bool = False


class TilemapBindingCommand(_CurrentEntryCommand):
    """One change to a tilemap's binding, as before/after snapshots.

    Sibling of :class:`PixelConfigCommand`, and for the same reason: the state
    is small and re-deriving the document from it is what applying *means*, so
    the command carries the configuration and never the bytes it produces. It
    stamps no revision — a binding is project state, not the entry's data, so
    the map is no more (or less) unsaved for having been re-pointed, though the
    *project* is, which needs nothing here (it is computed by re-serializing).

    Unlike the pixel switch there is no pre-validated payload: a tilemap load
    builds the document and its bound tiles together, so there is nothing to
    hand over half-done. So validation happens by *trying*, and the apply takes
    a failure back off — which leaves the same outcome the pixel switch reaches
    by refusing up front, as long as the dead step goes too. It does, on the
    **first** redo: a command marked obsolete inside ``push()`` is dropped
    instead of pushed, so a gesture that could not be read costs no step.

    A later undo or redo that fails is the ordinary
    ``docs/design/undo-redo.md`` §5 edge and is left alone — the state is
    restored and the step stays where the history put it, because removing a
    command from the middle of a stack strands every step underneath it.
    """

    def __init__(
        self, window: MainWindow, entry: Entry, text: str, before, after
    ) -> None:
        super().__init__(window, entry, text, before, after)
        self._pushed = False

    def redo(self) -> None:
        super().redo()
        self._pushed = True

    def _apply(self, state: TilemapBindingState) -> None:
        # Which direction this is, so the apply can ask what *the step* moved
        # rather than what the entry happens to hold. A push site that has
        # already pointed the entry at its new source, so the switch back to it
        # reads the right bytes (``_bind_tiles_from_file``), would otherwise look
        # from the inside like a step that changed nothing but a palette row —
        # and land in place, leaving the newly bound tiles unread.
        previously = self._before if state is self._after else self._after
        landed = self._window._apply_tilemap_binding(self._entry, state, previously)
        if not landed and not self._pushed:
            # The gesture could not be read and the apply put everything back, so
            # this step stands for nothing. Marked here rather than by the push
            # site because only ``redo()`` inside ``push()`` can still refuse the
            # command — after that, dropping it would strand the history below it.
            self.setObsolete(True)


class PaletteRegionsCommand(_CurrentEntryCommand):
    """One pin/unpin of palette regions, as before/after sets.

    Sibling of :class:`TileRearrangementCommand` in every respect that matters: a pinned
    region changes no bytes, so this **stamps no revision** and undoing it leaves
    the document exactly as dirty — or as clean — as it was. It is on the stack
    all the same, because pinning is an interaction the user will expect Ctrl+Z to
    take back, and a mis-pinned rectangle is tedious to undo by hand. It does make
    the *project* unsaved, which needs nothing here: that is computed by
    re-serializing and diffing.

    The sets are whole values rather than a delta. They hold only the pinned spans
    — a handful however large the file — so a snapshot is cheap, and restoring one
    cannot drift the way replaying a sequence of pins and unpins could.
    """

    def _apply(self, state: PaletteRegions) -> None:
        self._window._set_palette_regions(state)


class PaletteRowBaseCommand(_CurrentEntryCommand):
    """One move of the palette dock's Base Palette Row spin.

    Its own step rather than a field of the binding above, because the base is
    not a binding: a tile bank has one as much as a map does — a bank's per-tile
    rows count from it exactly as a map's cells do — and a pixel entry has no
    binding to carry it. Like a pinned region it stamps **no revision**: the base
    changes how the bytes are read, never what they are.

    The state is a pair, ``(entry, document)``, and both halves are needed. The
    entry's is the user's own answer and may be ``None`` — "whatever the file
    says" — while the document carries the base **in force**, which is the
    resolved number a render reads
    (:meth:`~celpix.ui.main_window.session.SessionMixin._row_base_for`). Carrying
    the resolved one is what lets undo put back the file's answer without a
    re-read: a pixel entry holds unsaved edits its document is the only copy of,
    so reloading it to recover a number would cost the user their work.
    """

    def _apply(self, state: tuple[int | None, int]) -> None:
        self._window._set_palette_row_base(self._entry, *state)


class PixelConfigCommand(_CurrentEntryCommand):
    """A pixel interpretation change: preset switch or header-skip change.

    Captures config parameters, never pixel bytes (``pixel_data`` can be a
    whole ROM): applying re-runs the pipeline. The push site pre-validates by
    loading once; that result rides in ``preloaded`` and is consumed by the
    first ``redo()``, so pushing never double-loads and a doomed config never
    lands on the stack.

    The **palette row** rides along because a new color count re-anchors it,
    and a re-anchor worked out again on undo would measure from the live row
    rather than the one the switch left.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        *,
        before: tuple[str, int, int],
        after: tuple[str, int, int],
        preloaded: pipeline.PixelData | None = None,
    ) -> None:
        # (preset_id, byte position, palette row)
        super().__init__(window, entry, text, before, after)
        self._preloaded = preloaded
        self._pending: pipeline.PixelData | None = None

    def redo(self) -> None:
        # Handed over here rather than read in _apply so it can only ever reach
        # the *first* redo; a later one re-runs the pipeline as an undo does.
        self._pending, self._preloaded = self._preloaded, None
        super().redo()

    def _apply(self, state: tuple[str, int, int]) -> None:
        preloaded, self._pending = self._pending, None
        preset_id, position, palette_row = state
        self._window._land_pixel_format(preset_id, position, preloaded, palette_row)


class PaletteCommand(_CurrentEntryCommand):
    """Any palette-source change, as a before/after :class:`PaletteState` pair.

    One class serves every push site (format switch, default/file/offset mode
    changes) — the sites differ only in how they compute the after state and
    in the label they pass as ``text``.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        *,
        before: PaletteState,
        after: PaletteState,
    ) -> None:
        super().__init__(window, entry, text, before, after)

    def _apply(self, state: PaletteState) -> None:
        self._window._land_palette_state(state)


class ColorEditCommand(QUndoCommand):
    """One palette entry's color changing, as a before/after ARGB pair.

    ``owner`` is the entry whose palette dirt this edit belongs to, and its
    document holds the palette: for a *file* palette that is the PALETTE entry
    (the graphic only mirrors it); for offset/custom it is the graphic itself.
    Anchoring on the entry keeps the edit on the palette it changed after the view
    moves to a different graphic sharing (or not sharing) it. The **document** is
    read off the owner when the command applies, never captured: a disk reload
    replaces an entry's document, and a captured one would take the undo onto a
    palette nothing shows while the owner's bytes moved without it.

    The view it returns to is a different question with a different answer: the
    entry on screen when the edit was made — the graphic being coloured, or the
    palette entry itself opened as swatches — whoever owns the colour
    (:meth:`MainWindow._return_to`). A file palette's owner is a PALETTE entry
    the user may never have opened; going there would revert the colour on a
    sheet of swatches rather than on the picture it was chosen against.

    Only the edited entry is captured, not the whole palette: consecutive edits to
    the *same* entry in the *same editor gesture* merge, so dragging a channel
    slider — which emits on every step — collapses into a single undo step rather
    than flooding the stack. A different entry, a new sitting of the editor, an
    eyedropper pick, a paste (or any other command) breaks the run.

    Forking a Custom palette off a read-only source is *not* part of this command:
    the window pushes that separately as a :class:`PaletteCommand` first, so undo
    peels the edit and the fork apart in the order they happened.
    """

    def __init__(
        self,
        window: MainWindow,
        owner: Entry,
        index: int,
        *,
        before: int,
        after: int,
        pixel_owner: Entry | None = None,
        pixel_owners: tuple[Entry, ...] = (),
        gesture: int | None = None,
    ) -> None:
        super().__init__(f"edit color {index}")
        # Which editor gesture made this edit; only edits of the same one merge
        # (None never does - a paste is always its own step).
        self._gesture = gesture
        self._window = window
        self._owner = owner
        # The view the edit was made from, which an undo returns to; ``owner``
        # is only where it lands. Constructed in the gesture that pushes it.
        self._made_in: Entry | None = window._workspace.current
        self._index = index
        self._before = before
        self._after = after
        # The palette pathway's revision on either side of this command, so an
        # undo hands the owner back the exact unsaved-state it had before.
        self._before_revision = owner.palette_revision
        self._after_revision = window._workspace.next_revision()
        # A palette that lives in somebody else's bytes persists through *their*
        # pixel pathway — a buffer-backed Offset palette inside a reordered
        # region, or an Entry palette read out of another entry altogether — so
        # ``pixel_owner`` is the entry the freshly encoded window is spliced into.
        self._pixel_owner = pixel_owner
        # And the entries that splice is also an edit to, each tokened on both
        # sides exactly as the palette revision is above. A **list** because one
        # colour can reach more than one: an Entry palette read out of a
        # composite lands in whichever pieces its window crosses, and a piece
        # that is itself a slice brings its parent along — the same widening
        # :class:`PixelEditCommand` already went through
        # (``docs/design/composite-entry.md``). The *after* token is shared (one
        # edit, one state) while each *before* differs, any of those entries
        # having been at an unsaved state of its own.
        owners = pixel_owners or ((pixel_owner,) if pixel_owner is not None else ())
        after_pixel = window._workspace.next_revision() if owners else 0
        self._before_pixel_owners = tuple((e, e.pixel_revision) for e in owners)
        self._after_pixel_owners = tuple((e, after_pixel) for e in owners)

    def id(self) -> int:
        return COLOR_EDIT_ID

    def mergeWith(self, other: QUndoCommand) -> bool:
        if (
            not isinstance(other, ColorEditCommand)
            or other._owner is not self._owner
            or other._made_in is not self._made_in
            or other._index != self._index
            or other._pixel_owner is not self._pixel_owner
            or self._gesture is None
            or other._gesture != self._gesture
        ):
            return False
        self._after = other._after
        self._after_revision = other._after_revision  # other's redo already ran
        self._after_pixel_owners = other._after_pixel_owners
        if self._after == self._before:
            # The run landed back on the original color — drop the empty step,
            # and with it the dirty mark the swallowed edits stamped on.
            self.setObsolete(True)
            self._window._workspace.set_palette_revision(
                self._owner, self._before_revision
            )
            for entry, revision in self._before_pixel_owners:
                self._window._workspace.set_pixel_revision(entry, revision)
        return True

    def redo(self) -> None:
        self._apply(self._after, self._after_revision, self._after_pixel_owners)

    def undo(self) -> None:
        self._apply(self._before, self._before_revision, self._before_pixel_owners)

    def _apply(
        self, argb: int, revision: int, pixel_owners: tuple[tuple[Entry, int], ...]
    ) -> None:
        with self._window._undo_apply():
            # Back to the view the colour was chosen in, then onto the owner's
            # document wherever that is: a file palette's lands on the PALETTE
            # entry, which every graphic mirroring it then shows.
            if (
                self._window._return_to(self._made_in, self._owner)
                and (doc := self._owner.doc) is not None
            ):
                self._window._apply_color_edit(
                    self._owner,
                    doc,
                    self._index,
                    argb,
                    revision,
                    pixel_owner=self._pixel_owner,
                    pixel_owners=pixel_owners,
                )


class PixelEditCommand(_EditModeCommand):
    """One pixel edit, as the before/after bytes of the regions it rewrote.

    Every graphics edit (paste, cut, clear, the drawing tools) lands as byte
    splices into the document's decompressed pixel data, so one command covers
    them all: the push site encodes whatever tiles it wants through the codec and
    hands over the resulting regions.

    Bytes rather than tiles, because bytes are the document's source of truth and
    a codec round-trips *pixels*, not bytes — re-encoding on undo could hand back
    something merely equivalent. Regions are bounded by the edited runs, so the
    snapshots stay small even on a multi-megabyte ROM.

    Several regions rather than one because a **rearranged** view
    (``tile_rearrangement``)
    scatters one gesture's tiles across the file: a stroke over what looks like
    four neighbouring tiles can be four splices far apart. It is still one
    interaction and so must still be one Ctrl+Z, which is why the list lives
    inside a single command rather than becoming several.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        *,
        regions: list[tuple[int, bytes, bytes]],  # (start, before, after), disjoint
        through: Entry | None = None,
    ) -> None:
        # ``entry`` is whose bytes these are; ``through`` is where they were
        # edited, and differs only for a pixel edit made on a **tilemap** — the
        # map borrows its art from the bound entry, so the dirt and the save
        # belong to that entry while the picture belongs to the map.
        #
        # The data pathway's revision on either side of this command, so an
        # undo hands the entry back the exact unsaved-state it had before.
        #
        # An edit is often an edit to more than one entry, so the second half is
        # a **list** of them. A slice's bytes live inside its parent's region, so
        # an edit to one is an edit to that file: it is folded into the parent's
        # buffer as it lands (``_propagate_pixel_edit``) and the file carries the
        # unsaved state too — exactly as a color edit inside a reordered region
        # carries its owner's (:class:`ColorEditCommand`). A **composite** owns no
        # bytes at all, so every piece the regions cross is such an owner, and a
        # piece that is itself a slice brings its parent as well
        # (``docs/design/composite-entry.md``).
        #
        # The *after* token is shared — one edit, one state — while each *before*
        # differs, since any of those entries may have been at an unsaved state
        # of its own before this command.
        splices = [(start, before) for start, before, _after in regions]
        owners = window._pixel_edit_owners(entry, splices)
        after_revision = window._workspace.next_revision()
        super().__init__(
            window,
            entry,
            text,
            (
                splices,
                entry.pixel_revision,
                tuple((owner, owner.pixel_revision) for owner in owners),
            ),
            (
                [(start, after) for start, _before, after in regions],
                after_revision,
                tuple((owner, after_revision) for owner in owners),
            ),
            through=through,
        )

    def _apply(
        self, state: tuple[list[tuple[int, bytes]], int, tuple[tuple[Entry, int], ...]]
    ) -> None:
        """Land every splice, as one refresh.

        The regions are disjoint (the push site merges anything that touches),
        so the order they land in doesn't matter — but the view must not be
        rebuilt between them, or a multi-region edit would flicker through
        half-applied states.

        The entry travels with the command rather than being read off the window:
        an edit made through a tilemap lands in a *different* entry than the one
        on screen, and one made in another entry lands after the reach above has
        switched to it — so "whose bytes" must not be re-asked at apply time.
        """
        self._window._apply_pixel_bytes(*state, entry=self._entry)


@dataclass(frozen=True)
class FloatState:
    """Pixels lifted off the page but not yet set down.

    A floating selection writes nothing until it lands, so the history can put
    one back simply by handing the grid — and the hole its move still owes
    (``source``; ``None`` for a paste, which removed nothing) — to the window
    again. Where it hovers is the selection rectangle the command already
    carries. The grid is held by reference, which is safe because the float is
    never mutated in place: a transform replaces it with a new grid.
    """

    grid: object
    source: QRect | None = None


class PixelSelectionCommand(_EditModeCommand):
    """One pixel-mode interaction that rewrote no bytes, as its before/after
    selection.

    Making, replacing, moving or dropping a pixel selection is a user action the
    history should step through, so it lands as its own command even though the
    document is untouched. The same class absorbs a *painting* gesture that
    happened to change nothing — both ends are then identical, and undo simply
    steps past it — so every pixel interaction costs exactly one step whether or
    not it moved a pixel.

    ``None`` on either end means "no selection". The rectangle is in image-pixel
    coordinates of the view window, like the live marquee it restores; a
    :class:`FloatState` alongside it says those pixels were *in the air* at that
    point, which is a selection state like any other because a float is written
    only when it lands.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        *,
        before: QRect | None,
        after: QRect | None,
        before_float: FloatState | None = None,
        after_float: FloatState | None = None,
    ) -> None:
        # The rectangles are copied: the caller's are the live marquee, which
        # moves on. Each travels paired with the float that was in the air at
        # that point, since a float is a selection state like any other.
        super().__init__(
            window,
            entry,
            text,
            (None if before is None else QRect(before), before_float),
            (None if after is None else QRect(after), after_float),
        )

    def _apply(self, state: tuple[QRect | None, FloatState | None]) -> None:
        self._window._apply_marquee(*state)


class RenameEntryCommand(_InPlaceCommand):
    """Rename of an entry — the change is visible in the files panel wherever
    you are, so the view does not move for it."""

    def __init__(
        self, window: MainWindow, entry: Entry, before: str, after: str
    ) -> None:
        super().__init__(window, entry, f'rename to "{after}"', before, after)

    def _apply(self, state: str) -> None:
        self._window._apply_entry_name(self._entry, state)


#: A **font entry**'s whole alphabet: the checkbox, the origin, how far past the
#: sheet the table is listed either way, the positional run and the named codes
#: (``docs/design/fontmap-entry.md`` §4). One state and not six commands because
#: the editor settles several at once — a template moves the origin and the run
#: together, and a paste can turn a named code back into an ordinary letter — and
#: each of those is one gesture to undo.
FontAlphabetState = tuple[bool, int, int, int, str, tuple[Glyph, ...]]


class FontAlphabetCommand(_CurrentEntryCommand):
    """What a **font entry**'s tiles spell, and which code each of them is.

    The one :class:`_CurrentEntryCommand` whose entry is not the one the change
    is *seen* on: the alphabet belongs to the font, and what it changes is every
    fontmap drawn through that font (``docs/design/fontmap-entry.md`` §3). So the
    apply names the font, and the reach goes to the view the row was settled in —
    the fontmap the user was reading it against, or the font itself when the
    sheet was typed up on its own. Going to the font from a fontmap would revert
    the row on a sheet of letters, on which a code means nothing at all.

    ``text`` is handed in rather than worked out here, because the editor is what
    knows which gesture produced the state: "paste 26 characters" and "edit font
    alphabet" can land identical values and are different things to undo.

    **Never merges**, unlike the cell command typing into the text window. A row
    of this table is a code's whole answer rather than a letter of a word: the
    user settles one, looks at the string, settles another somewhere else — so
    two rows are two things to take back, and a gesture that fills many at once
    (a fill-down, a template, a shift) is already reported as the single edit it
    is.
    """

    def _apply(self, state: FontAlphabetState) -> None:
        self._window._apply_font_alphabet(self._entry, state)


class SliceEditCommand(_InPlaceCommand):
    """Re-pointing a slice's coordinates (offset/length/codec/name).

    Undo restores the *coordinates* and re-reads the region — it cannot
    resurrect unsaved edits that were discarded when the document was
    dropped (the edit dialog warns before discarding them). Applied in
    place; a non-current slice reloads on its next activation.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        *,
        before: SliceParams,
        after: SliceParams,
    ) -> None:
        super().__init__(window, entry, f'edit slice "{after.name}"', before, after)

    def _apply(self, state: SliceParams) -> None:
        self._window._apply_slice_params(self._entry, state)


class InputsEditCommand(_InPlaceCommand):
    """Re-binding what one or several entries hand a plugin as its inputs.

    The state either way is **every target's whole binding map**, as a tuple of
    ``(entry, inputs)`` pairs: a bulk apply over a selection is one gesture and
    one step, and the maps are small (a handful of offsets), so a snapshot costs
    less than a delta's bookkeeping. Like :class:`SliceEditCommand` the apply
    re-reads each slice or map — the inputs decide what its bytes decode *to* —
    and cannot resurrect unsaved edits discarded with the dropped document (the
    window warns first). A **file**'s bindings feed only its compression
    preview, so that one re-runs the preview and drops nothing.

    ``entry`` is the target the window was opened on, which is what the command
    is filed against; the others ride along in the state.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        *,
        before: tuple[tuple[Entry, dict], ...],
        after: tuple[tuple[Entry, dict], ...],
    ) -> None:
        what = (
            f'inputs of "{entry.name}"'
            if len(after) == 1
            else f"inputs of {len(after)} entries"
        )
        super().__init__(window, entry, what, before, after)

    def _apply(self, state: tuple[tuple[Entry, dict], ...]) -> None:
        self._window._apply_inputs(state)


class CompositeEditCommand(_InPlaceCommand):
    """Re-listing a composite's pieces (its name and the runs it assembles).

    The composite twin of :class:`SliceEditCommand`, and the same shape for the
    same reason: what changed is which bytes arrive, so undo puts the list back
    and re-assembles. It is *cheaper* to undo than a slice edit is, because a
    composite has nothing unsaved of its own to lose — every edit made on one was
    deposited into its pieces as it landed, and those entries keep it across any
    number of re-assemblies (``docs/design/composite-entry.md``).

    Applied in place; a composite that is not on screen re-assembles on its next
    activation.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        *,
        before: CompositeParams,
        after: CompositeParams,
    ) -> None:
        super().__init__(window, entry, f'edit composite "{after.name}"', before, after)

    def _apply(self, state: CompositeParams) -> None:
        self._window._apply_composite_params(self._entry, state)


class ContainerEditCommand(_InPlaceCommand):
    """Re-pointing a file's file list, container, reshape and compression (Edit
    File Container…).

    The four settle together because they decide the same thing between them —
    which bytes the region even has — so one command carries all four, and undo
    puts the whole :class:`~celpix.ui.container_dialog.ContainerEdit` back and
    re-reads. Like :class:`SliceEditCommand` it restores the *coordinates*, not
    unsaved edits discarded when the documents were dropped (the dialog confirms
    before discarding them). A re-pointed file's slices and bookmarks move with
    it in both directions, since they are keyed by its first file.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        *,
        before: ContainerEdit,
        after: ContainerEdit,
    ) -> None:
        super().__init__(window, entry, f'edit container "{entry.name}"', before, after)

    def _apply(self, state: ContainerEdit) -> None:
        self._window._apply_container_edit(self._entry, state)


class ReorderEntryCommand(_InPlaceCommand):
    """Moving one row in the files pane — dragged, or Alt+Up/Down.

    The state either way is **the row this one sits in front of** (``None`` for
    last in its group), which is what makes one command cover both a one-step
    nudge and a drag across the whole group: a position is captured as a
    neighbour rather than as a number, so undo puts the row back where it was
    without having to reason about how far anything else shifted.

    The anchor is an :class:`~celpix.project.workspace.Entry`, held by identity
    like every other reference to one. It cannot go stale while this step is on
    the stack — a command that removed it would be undone before this one.

    The undo half also carries the **whole flat list** as it stood. A neighbour
    names a place on screen, where rows are grouped into sections, but the list
    behind it is one sequence: ``None`` puts a file back at the end of that
    sequence rather than at the end of its section, which reads the same and
    saves differently. Captured here rather than at the push sites so no site
    can forget it; the redo needs none, since from the restored list the move
    lands exactly where it first did.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        *,
        before: Entry | None,
        after: Entry | None,
    ) -> None:
        flat = list(window._workspace.entries)
        super().__init__(
            window, entry, f'move "{entry.name}"', (before, flat), (after, None)
        )

    def _apply(self, state: tuple[Entry | None, list[Entry] | None]) -> None:
        anchor, flat = state
        self._window._apply_reorder_entry(self._entry, anchor, flat)


class GroupOrderCommand(_InPlaceCommand):
    """Laying one group of rows in the files pane out in a given order — a sort,
    or a Move Up/Down over several selected rows at once.

    The state is the **whole group in order**, not a neighbour: both of those
    move most of a group at once, and the arrangement they replaced is not
    something the rows left behind can describe between them (nor, for a move,
    can the rows that travelled: the ones they passed shuffled the other way).
    Both directions are then the same operation — lay this list of rows out in
    this order — so an undone sort restores a hand-made arrangement exactly
    rather than approximately.

    One row moving is not this shape and stays :class:`ReorderEntryCommand`: it
    has a neighbour to name, and naming it is what lets the keyboard and the drag
    be one operation.

    The lists hold the same entries by identity, so a redo after later edits still
    names the rows it moved; a command that removed one of them would be undone
    before this one. The undo half carries the whole flat list too, for the
    reason :class:`ReorderEntryCommand` gives.
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        *,
        before: list[Entry],
        after: list[Entry],
    ) -> None:
        flat = list(window._workspace.entries)
        super().__init__(window, entry, text, (before, flat), (after, None))

    def _apply(self, state: tuple[list[Entry], list[Entry] | None]) -> None:
        order, flat = state
        self._window._apply_entry_order(order, flat)


class FolderLayoutCommand(_ProjectCommand):
    """Any change to the Files list's folders — a folder made, named, removed,
    or rows filed into one or out of one, by drag or by menu.

    One command for all of them because they all change the same thing, and a
    snapshot of it is small: the flat entry order, which folder each entry was
    put in, and every folder's name and parent
    (:class:`~celpix.project.folders.FolderSnapshot`). Both directions are then
    the same operation — put this arrangement back — and the panel follows by
    reconciling with the model rather than being told what moved. The flat
    order is in the snapshot because filing rows places them with the same
    ``reorder`` a drag uses, and only the whole list puts that back exactly.

    A project change rather than an entry's: folders group rows, they belong to
    no one entry, and the files pane shows the step wherever you are.
    """

    def __init__(
        self,
        window: MainWindow,
        text: str,
        *,
        before: FolderSnapshot,
        after: FolderSnapshot,
    ) -> None:
        super().__init__(window, text, before, after)

    def _apply(self, state: FolderSnapshot) -> None:
        self._window._apply_folder_layout(state)


class PasteEntriesCommand(QUndoCommand):
    """Adding the clipboard's (or a duplicate's) entries to the files pane.

    Shaped like :class:`AddEntryCommand` rather than derived from it because a
    paste is *several* rows at known positions and one of them may be a parent
    the paste had to open to hang the rest on — so the placements are captured
    up front and replayed in list order, the way an undone removal is restored.
    Holding the constructed entries means a redo puts back the very same objects,
    and anything that came to reference them in between still resolves.
    """

    def __init__(
        self,
        window: MainWindow,
        placements: list[tuple[int, Entry]],
        text: str,
        *,
        activate: Entry | None,
    ) -> None:
        super().__init__(text)
        self._window = window
        self._placements = placements
        self._activate = activate

    def redo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_paste_entries(self._placements, self._activate)

    def undo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_unpaste_entries(self._placements)


class AddEntryCommand(QUndoCommand):
    """Adding one entry to the files pane: an opened file or a new slice.

    Holds the constructed :class:`Entry` itself — undo removes it from the
    workspace but keeps the object, so redo restores it identically (same
    document, session, and identity for every later command that targets it).

    Undo removes the entry **alone**. A file opened under a slice or bookmark
    already in the list (one whose file was not open) adopts it — children are
    matched by path — and closing the file the ordinary way would take the
    adoptee with it, where the redo puts back only the file. Anything added
    under the file *after* it is on the stack above this step, so by the time
    this undo runs the only children left are the ones it found there.
    """

    def __init__(self, window: MainWindow, entry: Entry, text: str) -> None:
        super().__init__(text)
        self._window = window
        self._entry = entry

    def redo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_add_entry(self._entry)

    def undo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_close_entry(self._entry, with_children=False)


class RemoveEntriesCommand(QUndoCommand):
    """Removing an entry — and, for a file, the slices that go with it.

    Captures the removed entries with their list positions plus which entry
    was current, so undo reinstates the files pane exactly (parents re-insert
    before their slices because they sit at lower indices).

    **Tile bindings need no capture.** A binding holds the bound entry itself
    (:class:`~celpix.project.workspace.TileSource`), so closing a tile bank leaves
    every map still holding it — resolving to "not open" meanwhile — and the
    re-insert below puts the same object back and the maps are bound again. That
    is the whole of what identity buys over a position: nothing to snapshot, and
    nothing that can be restored inconsistently.
    """

    def __init__(
        self,
        window: MainWindow,
        root: Entry,
        *,
        victims: list[tuple[int, Entry]],
        was_current: Entry | None,
    ) -> None:
        super().__init__(f'remove "{root.name}"')
        self._window = window
        self._root = root
        self._victims = victims
        self._was_current = was_current

    def redo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_close_entry(self._root)

    def undo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_restore_entries(self._victims, self._was_current)


@dataclass(frozen=True)
class ParentState:
    """Everything a jump changes on the file it jumps into: the five things a
    save records for it, and the document they live on once it is loaded.

    Paste View Settings installs one on the entry on screen the same way, which
    is why the cell format is here although no jump moves it: a jump's state
    carries the parent's own, so only a paste ever changes it.

    ``doc`` is held as the object itself, the way an undone removal holds an
    ``Entry``: it carries the file's unsaved bytes, the palette it was showing
    and the view it was left on, so putting it back returns all of them at once
    and nothing has to be re-read. ``reread`` marks the state a jump *installs*
    the first time — the child's snapshot, with no document yet — which the
    apply reads the file under while keeping the bytes the old document held.
    """

    session: EntrySession | None
    pending_view: ViewOptions | None
    pending_palette: PaletteSource | None
    inputs: dict
    tilemap_preset_id: str | None = None
    doc: Document | None = None
    reread: bool = False


class EntryStateCommand(QUndoCommand):
    """An entry re-read under a new :class:`ParentState` — its format, palette,
    view and bindings — as one step.

    A step because what it rewrites is the entry's own recorded state, which a
    save writes, and the arrangement it replaces is nothing the rows left behind
    can describe. The two directions are the same operation over a
    :class:`ParentState` pair, but each captures the state it is leaving as it
    goes, so a redo puts back the very document the undo took away rather than
    re-reading, and the other way round. Only the first redo can refuse (the
    entry will not read under the new settings); it then leaves the entry as it
    was and marks itself obsolete, so the push drops it.

    ``land`` and ``position`` say where the first redo leaves the view: on a
    child's offset (a jump) or on a byte position counted from the view's
    position 0 (a paste, which keeps the view where it was standing).
    """

    def __init__(
        self,
        window: MainWindow,
        entry: Entry,
        text: str,
        target: ParentState,
        *,
        land: Entry | None = None,
        position: int | None = None,
    ) -> None:
        super().__init__(text)
        self._window = window
        self._parent = entry
        # Landed on by the first redo only.
        self._land = land
        self._position = position
        self._first = True
        self._before: ParentState | None = None
        self._after = target

    def redo(self) -> None:
        with self._window._undo_apply():
            leaving = self._window._parent_state(self._parent)
            landed = self._window._apply_parent_state(
                self._parent, self._after, land=self._land, position=self._position
            )
            if landed:
                self._before = leaving
            elif self._first:
                self.setObsolete(True)
            self._first = False
            self._land = self._position = None

    def undo(self) -> None:
        if self._before is None:
            return
        with self._window._undo_apply():
            leaving = self._window._parent_state(self._parent)
            if self._window._apply_parent_state(self._parent, self._before):
                self._after = leaving


class JumpToParentCommand(EntryStateCommand):
    """Jump to Source / Jump to Bookmark: the parent file shown under the child's
    settings, landed on the child's offset."""

    def __init__(
        self, window: MainWindow, parent: Entry, child: Entry, target: ParentState
    ) -> None:
        super().__init__(window, parent, f'jump to "{child.name}"', target, land=child)


@dataclass(frozen=True)
class LocatedState:
    """One entry's references as a Locate run found or left them.

    The palette sources are held as copies: relocation re-points them in place,
    and a later run over the same entry would otherwise rewrite the state this
    one has to put back. A loaded entry keeps its document and that document's
    palette alongside, since a palette that became reachable is loaded onto the
    document in place — the colors it showed before are nowhere else.
    """

    path: str
    extra_paths: tuple[str, ...]
    name: str
    missing_palette: PaletteSource | None
    pending_palette: PaletteSource | None
    doc: Document | None
    palette: tuple | None  # (palette, config, ctx, base bytes, edits) of ``doc``


class LocateFilesCommand(QUndoCommand):
    """One File ▸ Locate Missing Files run: every reference it re-pointed.

    The run is interactive — a file picker per missing file — so it is done
    before the push, and the first redo is a no-op. After that both directions
    are one shape: each touched entry's :class:`LocatedState`, captured as the
    state is left so the other direction can return to it exactly, plus the
    palette rows the run registered on the way (a file palette that became
    reachable is registered the moment it loads), which undo takes back out and
    redo re-inserts as the same objects.
    """

    def __init__(
        self,
        window: MainWindow,
        before: list[tuple[Entry, LocatedState]],
        added: list[tuple[int, Entry]],
        count: int,
    ) -> None:
        super().__init__(f"locate {count} file(s)")
        self._window = window
        self._states = before
        self._added = added
        self._done = True  # the run itself did the first redo's work

    def redo(self) -> None:
        if self._done:
            self._done = False
            return
        self._swap(restore_added=True)

    def undo(self) -> None:
        self._swap(restore_added=False)

    def _swap(self, *, restore_added: bool) -> None:
        with self._window._undo_apply():
            self._states = self._window._apply_located_states(
                self._states, self._added, restore_added=restore_added
            )


@dataclass(frozen=True)
class PaletteConsumerLink:
    """A graphic's File-mode link to a palette, captured before it is re-homed.

    Removing a file palette that graphics use converts each to a Custom copy; this
    records exactly how to relink it on undo — its path/offset and format, and
    whether its document was loaded (a loaded graphic re-mirrors from the restored
    palette; an unloaded one just re-points its pending source).
    """

    entry: Entry
    path: str
    offset: int
    preset_id: str
    loaded: bool


class RehomePaletteConsumersCommand(QUndoCommand):
    """Re-home the graphics rendering a file palette onto Custom copies of its
    colours, without removing the palette.

    The re-homing half of :class:`RemovePaletteWithConsumersCommand` on its own,
    for a palette that is about to stop *being* one: Edit File Container…
    converting a palette file to pixels or a tilemap leaves nothing for a
    File-mode graphic to render through, so each keeps the colours as its own
    first — pushed ahead of the conversion in one macro, so undo relinks them
    after the palette is a palette again.
    """

    def __init__(
        self, window: MainWindow, palette: Entry, consumers: list[PaletteConsumerLink]
    ) -> None:
        super().__init__(f'release "{palette.name}" from its graphics')
        self._window = window
        self._palette = palette
        self._consumers = consumers

    def redo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_rehome_palette_consumers(self._palette, self._consumers)

    def undo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_relink_palette_consumers(self._consumers)


class RemovePaletteWithConsumersCommand(QUndoCommand):
    """Remove a file palette that graphics use, re-homing each as a Custom copy.

    Deleting a shared palette would strand the graphics that render it, so each
    keeps the colors as its own Custom palette — project-stored, so this is a
    change to the *project*, never to the graphic's own bytes. Undo re-registers
    the palette at its old list position and relinks every graphic back to it.

    ``victims`` are the palette and the slices cut from it with their list
    positions, exactly as :class:`RemoveEntriesCommand` captures them: a palette
    file is sliced like any file, and its slices go with it and come back with
    it (``docs/design/palette-editing.md`` §2).
    """

    def __init__(
        self,
        window: MainWindow,
        palette: Entry,
        *,
        victims: list[tuple[int, Entry]],
        was_current: Entry | None,
        consumers: list[PaletteConsumerLink],
    ) -> None:
        super().__init__(f'remove "{palette.name}"')
        self._window = window
        self._palette = palette
        self._victims = victims
        self._was_current = was_current
        self._consumers = consumers

    def redo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_remove_palette_to_custom(self._palette, self._consumers)

    def undo(self) -> None:
        with self._window._undo_apply():
            self._window._apply_restore_palette_consumers(
                self._victims, self._was_current, self._consumers
            )
