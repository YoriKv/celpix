"""Editing one color: the shared editor dialog, the eyedropper, the write-back.

One non-modal :class:`~celpix.ui.color_editor.ColorEditorDialog` is reused and
*retargeted* as the palette selection moves, so clicking through the grid with
the editor open works the way it reads.

What the editor offers is probed from the palette's own codec rather than
declared: whether to show an alpha input, and the "Stored as" preview that
round-trips the color through the format so the precision loss is visible
*before* it is written. An edit marks only its own entry, because a color codec
does not round-trip *bytes* - Write splices the edited entries into the bytes
the palette was read from and leaves every other one exactly as found.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QUndoCommand
from PySide6.QtWidgets import QMenu

from celpix.core.document import Document
from celpix.core.errors import PipelineError
from celpix.core.palette import format_argb
from celpix.pipeline import pipeline
from celpix.project.workspace import (
    Entry,
    EntryKind,
    PaletteMode,
    entry_palette_entry,
)
from celpix.ui import clipboard
from celpix.ui.color_editor import ColorEditorDialog
from celpix.ui.undo_commands import (
    ColorEditCommand,
)

if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


class ColorEditingMixin(_Host):
    """The color editor dialog, eyedropper, and what a color edit writes back.

    A slice of :class:`~celpix.ui.main_window.window.MainWindow`, not a
    standalone object: it reads and writes the window's own widgets and its
    single live ``_doc``. See the module docstring for what it owns, and the
    package docstring for why these are mixins.
    """

    def _refresh_color_details(self) -> None:
        """Render the panel's selected color into the details readout.

        The position reads as palette row + color-within-it (the pixel format's
        index space sizes the palette row), matching how tiles actually reference
        the entry - not as a flat palette index.
        """
        index = self._palette_panel.selected_index()
        palette = self._shown_palette()
        if index is None or index >= len(palette):
            text = "No color selected"
        else:
            row, color = divmod(index, self._index_space())
            argb = palette.color(index)
            a = (argb >> 24) & 0xFF
            r = (argb >> 16) & 0xFF
            g = (argb >> 8) & 0xFF
            b = argb & 0xFF
            text = (
                f"Palette Row {row} · Color {color} (${color:X})"
                f" · {format_argb(argb)}\n"
                f"R {r}  G {g}  B {b}  A {a}"
            )
        # Runs on every view refresh (navigation included) - skip the label
        # update when nothing about the selection changed.
        if text != self._color_details.text():
            self._color_details.setText(text)

    # -- color editing ----------------------------------------------------
    def _on_palette_color_selected(self, _index: int) -> None:
        """A new swatch is selected: update the readout and retarget any editor.

        The open editor follows the selection rather than pinning to the entry
        it opened on - clicking through the grid with the editor up is the
        natural way to work through a palette.
        """
        self._refresh_color_details()
        self._sync_color_editor(retarget=True)

    def _open_color_editor(self, index: int) -> None:
        """Open (or raise) the shared color editor on palette entry ``index``."""
        # Editing needs somewhere to put the color: a graphic's palette, or a
        # .pal shown on its own. The idle default has nowhere, so it stays a
        # read-only display rather than opening an editor that can't apply.
        doc = self._palette_doc()
        if doc is None or index >= len(doc.palette):
            return
        dialog = self._color_editor
        if dialog is None:
            dialog = ColorEditorDialog(self)
            dialog.editor.color_changed.connect(self._on_color_changed)
            dialog.editor.pick_toggled.connect(self._set_pick_mode)
            dialog.closed.connect(self._on_color_editor_closed)
            dialog.rejected.connect(self._on_color_editor_cancelled)
            self._color_editor = dialog
        self._sync_color_editor(retarget=True)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _sync_color_editor(self, *, retarget: bool = False) -> None:
        """Point the open editor at the selected entry's current color.

        Called on every view refresh, so it must be inert when nothing moved:
        rewriting the inputs unconditionally would clobber a half-typed hex
        value. ``retarget`` additionally re-titles the window, re-reads the
        stored-as quantizer for the current mode, and re-arms Revert.

        A palette that moved out from under the editor retargets it even when the
        caller didn't ask: an entry switch, a mode change or an undo landing in
        another entry leaves the same index selected on a *different* palette,
        and an editor still armed with the old one's color would have Cancel
        write it there.
        """
        dialog = self._color_editor
        doc = self._palette_doc()
        if dialog is None or doc is None:
            return
        index = self._palette_panel.selected_index()
        if index is None or index >= len(doc.palette):
            return
        color = doc.palette.color(index)
        target = (self._palette_owner_entry(), doc, index)
        if not self._is_color_edit_target(target):
            retarget = True
        if retarget:
            self._color_edit_target = target
            self._color_edit_gesture += 1
            self._color_edit_fork = None
            dialog.set_entry_label(self._color_entry_label(index))
            dialog.editor.set_alpha_enabled(self._palette_stores_alpha())
            dialog.editor.set_quantizer(self._palette_quantizer())
        if retarget or color != dialog.editor.color():
            dialog.editor.set_color(color, mark_original=retarget)

    def _is_color_edit_target(self, target: tuple) -> bool:
        """Whether ``target`` is the (owner, document, index) the editor is on -
        by identity, since two graphics' palettes can hold equal colors."""
        held = self._color_edit_target
        return (
            held is not None
            and held[0] is target[0]
            and held[1] is target[1]
            and held[2] == target[2]
        )

    def _color_entry_label(self, index: int) -> str:
        row, color = divmod(index, self._index_space())
        return f"entry {index} (palette row {row}, color {color})"

    def _palette_stores_alpha(self) -> bool:
        """Whether the editor should offer an alpha input for this palette.

        Only a format that really carries an alpha field does. Default and
        Custom palettes are never encoded, so there is no format to ask - and
        their colors come from opaque sources, so alpha stays hidden there too
        rather than inviting edits nothing downstream honours.
        """
        doc = self._palette_doc()
        if doc is None or not self._palette_mode.has_source:
            return False
        try:
            return pipeline.palette_has_alpha(
                doc.palette_config.interpret_preset_id, self._registry
            )
        except PipelineError:
            return False

    def _palette_quantizer(self) -> Callable[[int], int] | None:
        """The round trip behind the editor's "Stored as" preview, or ``None``.

        Only the modes that re-encode through a color codec have one. A custom
        palette holds ARGB verbatim in the project and the generated default is
        never written at all, so neither can lose precision - showing them a
        lossless preview would just be noise.
        """
        doc = self._palette_doc()
        if doc is None or not self._palette_mode.has_source:
            return None
        preset_id = doc.palette_config.interpret_preset_id
        registry = self._registry
        return lambda argb: pipeline.quantize_color(argb, preset_id, registry)

    def _on_color_changed(self, argb: int) -> None:
        """The editor moved a color - fork if needed, then push the edit.

        The edit targets whatever *owns* the on-screen palette: the linked PALETTE
        entry (and its document) in File mode, or the current graphic in every
        other mode. So editing a file palette dirties the palette entry, not the
        graphic that happens to render it.
        """
        if self._workspace.current is None or self._applying_undo:
            return
        index = self._palette_panel.selected_index()
        if index is None:
            return
        doc = self._palette_doc()
        if doc is None:
            return
        if self._color_editor is not None and not self._is_color_edit_target(
            (self._palette_owner_entry(), doc, index)
        ):
            # The palette moved under an editor no refresh has caught up with
            # yet: the color is the old swatch's, not an edit of this one.
            self._sync_color_editor(retarget=True)
            return
        # A colour put back unchanged is no edit — the Hex box re-announces the
        # colour it holds on every Enter — and must not fork a Default or
        # Emulator palette to Custom over nothing.
        if index < len(doc.palette) and doc.palette.color(index) == argb:
            return
        # Forking is its own undo step, so it happens before the edit itself.
        if self._palette_needs_fork():
            self._fork_custom_palette()
            self._color_edit_fork = self._top_command()
            # The fork re-homed the palette; keep the editor on it, same gesture.
            doc = self._palette_doc()
            self._color_edit_target = (self._palette_owner_entry(), doc, index)
        owner = self._palette_owner_entry()
        if owner is None or doc is None or index >= len(doc.palette):
            return
        before = doc.palette.color(index)
        if before == argb:
            return
        pixel_owner = self._palette_pixel_owner()
        # The entry the colour is **written through**, which is not always the one
        # clicked: a tied entry's byte is never displayed and never written, so
        # whether the edit can land and whose bytes it dirties are the owner's
        # answers (:meth:`_shared_color_entries`). The command still carries the
        # clicked index, which is what the editor is sitting on and what a merge
        # compares.
        written = self._shared_color_entries(doc, index, pixel_owner)[0]
        refusal = self._color_edit_refusal(written)
        if refusal is not None:
            self.statusBar().showMessage(refusal)
            return
        self._push_command(
            ColorEditCommand(
                self,
                owner,
                index,
                before=before,
                after=argb,
                # A palette living in somebody else's bytes persists through that
                # entry's pixel pathway; None where the palette writes its own.
                pixel_owner=pixel_owner,
                pixel_owners=self._palette_pixel_owners(pixel_owner, written),
                gesture=self._color_edit_gesture,
            )
        )

    def _palette_pixel_owner(self) -> Entry | None:
        """The entry whose pixel bytes a color edit has to be spliced into.

        Two palettes live in somebody else's region and so have no writable
        pathway of their own: a buffer-backed **Offset** palette inside a
        reordered owner, and an **Entry** palette read out of another entry
        altogether. A **File** palette is the third: its bytes are the PALETTE
        entry's own document, whose swatches, slices and composites read them,
        so the colour lands there and everything reading those bytes follows
        (``docs/design/palette-editing.md`` §2). ``None`` for every other mode,
        where either the palette's own pathway writes it (a plain Offset window)
        or nothing is ever encoded at all (Default, Custom).
        """
        return (
            self._offset_palette_pixel_owner()
            or self._entry_palette_pixel_owner()
            or self._file_palette_pixel_owner()
        )

    def _file_palette_pixel_owner(self) -> Entry | None:
        """The PALETTE entry whose bytes hold the on-screen File palette.

        :meth:`~...palette_entry.PaletteEntryMixin._entry_palette_pixel_owner`
        one mode over: the linked palette entry, when its document reads as
        swatches — an error palette has no bytes that decoded, so a colour edit
        on it stays on the palette half and forks nothing.
        """
        if self._palette_mode is not PaletteMode.FILE or self._doc is None:
            return None
        owner = self._linked_palette_entry()
        if owner is None or owner.doc is None or owner.doc.bytes_per_tile == 0:
            return None
        return owner if owner.doc.pixel_config.write_enabled else None

    def _palette_pixel_owners(
        self, pixel_owner: Entry | None, index: int
    ) -> tuple[Entry, ...]:
        """Every entry editing colour ``index`` is also an edit to, in stamping order.

        One for a reordered Offset owner — the file the region belongs to, whose
        whole buffer that palette's write carries — and, for an Entry palette
        read out of a composite, whichever pieces that one colour's **read unit**
        falls in plus any parent they owe a fold to
        (``docs/design/composite-entry.md``). The unit and not the window: a
        colour must not dirty a piece whose bytes it never touched.
        """
        if pixel_owner is None:
            return ()
        if self._palette_mode is PaletteMode.ENTRY:
            return self._palette_entry_owners(pixel_owner, index)
        return (pixel_owner,)

    def _shared_color_entries(
        self, doc: Document, index: int, pixel_owner: Entry | None
    ) -> tuple[int, ...]:
        """The entries that show ``index``'s stored colour, **owner first**.

        Where the hardware draws one stored colour at several entries — the NES
        backdrop in every background row's first slot — an edit to any of them is
        an edit to all of them, and only the owner's byte is ever written
        (:func:`~celpix.pipeline.pipeline.shared_palette_entries`). So this is
        both what the edit paints and *which entry it is written through*: the
        refusal, the owners that go dirty and the deposit all have to be asked of
        the same one.

        Asked wherever the colour is **encoded back into bytes**, which is not the
        same question as this pathway being writable: an Entry palette and a
        buffer-backed Offset one are write-off here and persist through their
        owner's pixel pathway all the same. A palette nothing encodes — Default,
        Custom — is a plain list of colours with no stored byte to tie two of them
        together, so there every entry is its own.
        """
        if not (doc.palette_config.write_enabled or pixel_owner is not None):
            return (index,)
        return pipeline.shared_palette_entries(
            doc.palette_config.interpret_preset_id,
            index,
            len(doc.palette),
            self._registry,
        )

    def _color_edit_refusal(self, index: int) -> str | None:
        """Why this color cannot be edited where it sits, or None if it can.

        One mode has an answer: an **Entry** palette whose bytes fall on a
        composite's pad, or in a run whose source is closed, has nowhere the edit
        could be deposited (:meth:`~...palette_entry.PaletteEntryMixin.
        _entry_palette_refusal`). Every other mode either holds the edit or forks
        to Custom first (:meth:`_palette_needs_fork`).
        """
        if self._palette_mode is not PaletteMode.ENTRY:
            return None
        return self._entry_palette_refusal(index)

    def _palette_needs_fork(self) -> bool:
        """Whether a color edit must fork the palette to Custom before landing.

        Every mode that can't hold an edit does - and so does an Offset palette
        with no way back to its bytes: one cut from a reordered region whose
        owner can't write the region back has neither a file span of its own nor
        a buffer to splice into, and the project keeps only its offset. An edit
        left there would undo and redo like any other and then vanish on save.
        """
        if not self._palette_mode.holds_edits:
            return True
        if self._palette_mode is not PaletteMode.OFFSET or self._doc is None:
            return False
        return (
            not self._doc.palette_config.write_enabled
            and self._offset_palette_pixel_owner() is None
        )

    def _top_command(self) -> QUndoCommand | None:
        """The command the last push left on top of the stack, or None."""
        index = self._undo_stack.index()
        return self._undo_stack.command(index - 1) if index > 0 else None

    def _on_color_editor_cancelled(self) -> None:
        """Cancel has reverted the edits; take back the fork they needed too.

        An edit to a Default or Emulator palette first forks it into a Custom one
        (its own step), and the revert only dissolves the edit - leaving the
        entry switched to Custom, which a save records. When the fork this
        sitting made is back on top with nothing after it, the sitting changed
        nothing else, so it is undone as well.
        """
        fork = self._color_edit_fork
        self._color_edit_fork = None
        if (
            fork is not None
            and self._undo_stack.index() == self._undo_stack.count()
            and self._top_command() is fork
        ):
            self._undo_stack.undo()

    def _apply_color_edit(
        self,
        owner: Entry,
        doc: Document,
        index: int,
        argb: int,
        revision: int,
        *,
        pixel_owner: Entry | None = None,
        pixel_owners: tuple[tuple[Entry, int], ...] = (),
    ) -> None:
        """Land one color on ``doc`` - :class:`ColorEditCommand`'s apply.

        ``doc`` is the palette's *owning* document (a PALETTE entry's in File mode,
        else the graphic's own). Never mutates in place: undo snapshots hold the
        palette by reference, so the edit swaps in a new one
        (:meth:`Palette.with_color`).
        """
        shared = self._shared_color_entries(doc, index, pixel_owner)
        palette = doc.palette
        for member in shared:
            if member < len(palette):
                palette = palette.with_color(member, argb)
        doc.palette = palette
        index = shared[0]
        # Mark the entry so Write splices just this one back, leaving every
        # other entry's bytes exactly as they were read (a color codec doesn't
        # round-trip bytes - see Document.palette_base_bytes). The mark survives an
        # undo: re-encoding an unchanged color is harmless, and the entry is
        # clean again anyway once its revision walks back to the saved one. Each
        # apply marks it afresh, undo included, because on a palette file bytes
        # landing over the entry take the mark away (``_redecode_palette_entry``).
        doc.palette_edits.add(index)
        # A file/offset palette now differs from its bytes on disk - dirt on the
        # *palette* pathway of its owner (the PALETTE entry for a file palette, the
        # graphic itself for an offset one), so a graphic Write never rewrites the
        # picture for a color edit. A custom palette is saved with the project, so
        # write_enabled is off and it dirties nothing.
        if doc.palette_config.write_enabled:
            self._workspace.set_palette_revision(owner, revision)
        # A palette that lives in somebody else's bytes has no file span of its
        # own: the edit persists by landing in that entry's pixel bytes, whose
        # ordinary Write puts them on disk - so it is *its* pixel pathway that
        # goes dirty, and every entry the splice crosses with it.
        if pixel_owner is not None:
            # Which of the two it is, asked of the **binding** rather than of the
            # session's mode: a session's mode is only written on an entry
            # switch, so the graphic on screen would answer for the mode it was
            # opened with. An owner that *is* this entry's palette source is the
            # entry case by construction; an Offset owner is never one. A file
            # holding its own Offset palette lands the same way — a deposit into
            # its own bytes — unless it is a **map**, whose bytes are its cells
            # and not the art the deposit would paint
            # (:meth:`~...palette_offset.PaletteOffsetMixin._land_in_cells`).
            own_map = (
                owner is pixel_owner and owner.doc is not None and owner.doc.is_tilemap
            )
            if not own_map and (
                entry_palette_entry(owner) is pixel_owner or owner is pixel_owner
            ):
                # ``index`` is the **marked** one, which is what was encoded into
                # the splice base — the one whose read unit the deposit carries.
                # A File palette is the second case: the owner *is* the palette
                # entry, and the colour lands in its own swatch bytes by the
                # same deposit an Entry palette makes into its source.
                moved = self._sync_entry_palette_bytes(doc, pixel_owner, index, owner)
                # Every *other* graphic reading any of those bytes as its palette
                # is now showing colours that have moved
                # (``_redecode_entry_palettes`` is the one place that is
                # answered); this one holds them already.
                self._redecode_entry_palettes(moved, skip=owner)
            else:
                self._sync_offset_palette_bytes(doc, pixel_owner)
            for entry, pixel_revision in pixel_owners:
                self._workspace.set_pixel_revision(entry, pixel_revision)
        # A file palette is shown by every graphic that references it: push the new
        # colors onto all of them so one edit updates them together.
        if owner.kind is EntryKind.PALETTE:
            self._mirror_palette(owner)
        self._refresh_view()  # also re-syncs the open editor

    def _set_pick_mode(self, on: bool) -> None:
        """Arm/disarm the eyedropper across every surface that can be sampled."""
        self._canvas.set_eyedropper(on)
        self._palette_panel.set_eyedropper(on)
        if on:
            self.statusBar().showMessage("Eyedropper: click a pixel or a swatch.")

    def _on_color_picked(self, argb: int) -> None:
        """A sampled color fills the editor and applies as an ordinary edit."""
        dialog = self._color_editor
        self._set_pick_mode(False)
        if dialog is None:
            return
        dialog.editor.set_pick_active(False)
        # set_color is deliberately signal-free, so the edit is pushed by hand.
        # A pick is a gesture of its own: it must not merge into the slider
        # drag before it.
        self._color_edit_gesture += 1
        dialog.editor.set_color(argb)
        self._on_color_changed(argb)

    def _on_color_editor_closed(self) -> None:
        self._color_editor = None
        self._color_edit_target = None
        self._color_edit_fork = None
        self._set_pick_mode(False)

    # -- clipboard --------------------------------------------------------
    def _active_palette_row(self) -> tuple[int, int]:
        """``(start, count)`` of the palette row the grid outlines right now.

        The window into the palette a tile's indices actually reference — the
        palette row times the format's index space — the unit Copy/Paste
        Palette row and Edit Palette's row scope work on
        (:meth:`~...palette_edit.PaletteEditMixin._palette_edit_indices`). The outlined
        row rather than Palette Row's, which differ while the grid edits a
        selection's row
        (:meth:`~...palette_regions.PaletteRegionsMixin._outlined_palette_row`):
        the row acted on is the row on show.
        """
        count = self._index_space()
        return self._outlined_palette_row() * count, count

    def _copy_palette_color(self) -> None:
        """Copy the selected swatch's color to the system clipboard.

        Goes out both as a lossless celPix payload and as ``#RRGGBB``/
        ``#AARRGGBB`` text, so it pastes back verbatim here and into any other
        program that reads hex.
        """
        index = self._palette_panel.selected_index()
        palette = self._shown_palette()
        if index is None or index >= len(palette):
            return
        color = palette.color(index)
        clipboard.put_colors([color])
        self.statusBar().showMessage(f"Copied color {clipboard.color_text(color)}.")

    def _copy_palette_row(self) -> None:
        """Copy the whole active palette row's colors to the clipboard."""
        start, count = self._active_palette_row()
        palette = self._shown_palette()
        n = max(0, min(count, len(palette) - start))
        if n == 0:
            self.statusBar().showMessage("No palette row colors to copy.")
            return
        clipboard.put_colors([palette.color(start + k) for k in range(n)])
        self.statusBar().showMessage(f"Copied palette row ({n} colors).")

    def _paste_palette_color(self) -> None:
        """Write the clipboard's color onto the selected swatch, as one undo step.

        A run of clipboard colors pastes only its first here: the grid selects
        one entry at a time (Paste Palette row fills a range).
        """
        if self._palette_doc() is None or self._applying_undo:
            return
        index = self._palette_panel.selected_index()
        if index is None:
            self.statusBar().showMessage("Select a swatch to paste a color onto.")
            return
        colors = clipboard.take_colors()
        if not colors:
            self.statusBar().showMessage("No color on the clipboard to paste.")
            return
        if self._write_colors_at(index, colors, 1, "paste color"):
            self.statusBar().showMessage(
                f"Pasted color {clipboard.color_text(colors[0])}."
            )
        else:
            self.statusBar().showMessage("Clipboard color matches the selection.")

    def _paste_palette_row(self) -> None:
        """Fill the active palette row with the clipboard's colors, as one undo step."""
        if self._palette_doc() is None or self._applying_undo:
            return
        colors = clipboard.take_colors()
        if not colors:
            self.statusBar().showMessage("No colors on the clipboard to paste.")
            return
        start, count = self._active_palette_row()
        if self._write_colors_at(start, colors, count, "paste palette row"):
            self.statusBar().showMessage("Pasted colors into the palette row.")
        else:
            self.statusBar().showMessage("Clipboard colors match the palette row.")

    def _write_colors_at(
        self, start: int, colors: list[int], limit: int, text: str
    ) -> bool:
        """Write ``colors`` onto entries ``[start, start+limit)``; True if any changed.

        The one landing for a run of colours — a paste, and the Edit Palette
        window's result (:mod:`~celpix.ui.main_window.palette_edit`). Clamped
        to both the run and the palette's end, and only the entries that
        actually differ are written, so an identical run is a no-op. The edits
        take the same write-back as an editor edit — forking a read-only source
        to a Custom palette first — and, when more than one lands, are grouped
        in a macro named ``text`` so the whole run undoes in a single step.
        """
        palette = self._shown_palette()
        span = max(0, min(len(colors), limit, len(palette) - start))
        changed = [
            (start + k, colors[k])
            for k in range(span)
            if palette.color(start + k) != colors[k]
        ]
        # The parts of a paste that can be honoured are, which is the rule a
        # stroke over a composite's pad already follows: an Entry palette whose
        # window crosses bytes nothing owns takes the colors beside them and
        # says so, rather than refusing the whole gesture.
        refusals = [self._color_edit_refusal(at) for at, _argb in changed]
        changed = [
            pair for pair, why in zip(changed, refusals, strict=True) if why is None
        ]
        refused = next((why for why in refusals if why is not None), None)
        if refused is not None:
            self.statusBar().showMessage(refused)
        if not changed:
            return False
        fork = self._palette_needs_fork()
        grouped = len(changed) > 1 or fork
        if grouped:
            self._undo_stack.beginMacro(text)
        try:
            # Inside the macro, so undo peels the fork off with the edits.
            if fork:
                self._fork_custom_palette()
            owner = self._palette_owner_entry()
            doc = self._palette_doc()
            pixel_owner = self._palette_pixel_owner()
            if owner is not None and doc is not None:
                for index, argb in changed:
                    before = doc.palette.color(index)
                    if before != argb:
                        # No gesture: a paste is a step of its own and never
                        # merges with an editor edit on the same swatch.
                        self._push_command(
                            ColorEditCommand(
                                self,
                                owner,
                                index,
                                before=before,
                                after=argb,
                                pixel_owner=pixel_owner,
                                # Per colour, not per paste: each one lands in
                                # its own read unit, so each one's owners are
                                # the entries *that* unit falls in — the unit of
                                # the entry it is written through
                                # (:meth:`_shared_color_entries`).
                                pixel_owners=self._palette_pixel_owners(
                                    pixel_owner,
                                    self._shared_color_entries(doc, index, pixel_owner)[
                                        0
                                    ],
                                ),
                            )
                        )
        finally:
            if grouped:
                self._undo_stack.endMacro()
        return True

    def _show_palette_menu(self, pos) -> None:  # noqa: ANN001 — Qt supplies a QPoint
        """The palette grid's right-click menu: copy/paste a color or the palette row.

        Built on demand (like the canvas menu) so Paste reflects the live
        clipboard. The shortcuts shown mirror what the grid handles itself, and
        "&" marks each entry's mnemonic - the Copy/Paste pair takes the letter of
        its own shortcut, the palette row pair what is left.
        Copying works off whatever is displayed; pasting needs a palette that
        can hold the colors, which the read-only idle default is not.
        """
        editable = self._palette_doc() is not None
        has_selection = self._palette_panel.selected_index() is not None
        can_paste = editable and clipboard.has_colors()
        menu = QMenu(self)
        for label, slot, shortcut, enabled in (
            (
                "&Copy Color",
                self._copy_palette_color,
                QKeySequence.StandardKey.Copy,
                has_selection,
            ),
            (
                "&Paste Color",
                self._paste_palette_color,
                QKeySequence.StandardKey.Paste,
                has_selection and can_paste,
            ),
            (None, None, None, None),  # separator
            ("Copy Palette &Row", self._copy_palette_row, "Ctrl+Alt+C", True),
            ("Paste Palette Ro&w", self._paste_palette_row, "Ctrl+Alt+V", can_paste),
        ):
            if label is None:
                menu.addSeparator()
                continue
            action = menu.addAction(label)
            action.setShortcut(shortcut)
            action.setEnabled(enabled)
            action.triggered.connect(slot)
        # Parented to the window, so without this every right-click would leave
        # a menu alive until the window closes.
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.exec(self._palette_panel.mapToGlobal(pos))
