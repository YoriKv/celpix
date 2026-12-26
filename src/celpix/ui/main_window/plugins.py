"""Reloading plugins: F5's hot reload, and a project's own plugins folder.

Both rebuild the registry through the reloader the app injects (the window
knows which project is open, the app knows where plugins live), then bring the
preset pickers and the open entry back in step with what the registry now has.
Neither is an edit: the re-decode goes through the application paths, never a
command, so a refresh leaves the undo history alone.

A slice of :class:`~celpix.ui.main_window.window.MainWindow`. It reads
``_registry``, ``_plugin_issues``, ``_reload_plugins`` and
``_codec_faults_seen``, all created in ``MainWindow.__init__``, and refills the
preset combos :meth:`~...interpretation.InterpretationMixin._build_toolbar` and
the palette dock build.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from celpix.core.capabilities import ContentKind
from celpix.core.errors import Stage
from celpix.project.workspace import (
    Entry,
    EntryKind,
    PresetRepair,
    repair_presets,
    stand_in_again,
)
from celpix.ui.searchable_combo import fill_grouped, preset_rows
from celpix.ui.undo_commands import PaletteState
from celpix.ui.widgets import counted, signals_blocked

if TYPE_CHECKING:
    from celpix.core.document import Document

    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


class PluginsMixin(_Host):
    """The plugin registry's reload, and the pickers that list it.

    A slice of :class:`~celpix.ui.main_window.window.MainWindow`, not a
    standalone object; see the module docstring for the state it reads.
    """

    def _refresh_plugins(self) -> None:
        """Developer aid: reload plugins from disk and re-run on the open file.

        Rebuilds the registry from both plugin roots - the user's folder and the
        open project's own (:meth:`_load_project_plugins`) - picking up
        added/changed/removed presets and code plugins (a changed code plugin
        passes the trust gate; one in your own folder that you approved this
        run reloads without a prompt, one of the project's asks again),
        refreshes the preset menus, and re-decodes the currently open
        pixel/palette through the reloaded plugins.

        The pixel re-run goes back to disk so a reloaded Read/Decompress plugin
        is exercised too - except on an entry with unsaved edits, which live only
        in the loaded bytes and a re-read would throw away. There the refresh
        reinterprets what is in memory, so a changed *codec* still takes effect
        and the edits survive; a re-read happens on the entry's next load.

        **A tilemap is re-read whole instead** (:meth:`~...tilemap_bar.
        TilemapBarMixin._reload_tilemap`), because its pixel half is not its own:
        the tiles come from the entry it is bound to, and running the pixel
        pathway over *this* entry's bytes would decode the map's own cells as
        tiles and draw noise over a picture that was right. That path re-reads
        both halves under the binding, so the reloaded plugins are still
        exercised, and it carries the same unsaved-edit rule.

        **An entry whose format went missing, or came back,** is read again
        through the one it now has (:meth:`_reread_moved`), on screen or not.
        Neither is an edit: the project goes on naming the wanted format, so a
        round trip leaves it as it was.
        """
        if self._reload_plugins is None:
            return
        entry = self._workspace.current
        # The repair below works on the sessions, and the current one's is as old
        # as the last switch.
        self._capture_session()
        # With the open project's path, so the scan covers its own plugins/
        # folder too - F5 is the way to pick up an edit there, exactly as it is
        # for the user's folder.
        self._swap_registry(self._project_path)
        # Reloaded code is new code: a crash it still has is news again.
        self._codec_faults_seen.clear()
        # A refresh can *remove* a format as easily as add one — a deleted preset
        # file, a plugin that no longer passes the trust gate — so the open
        # entries are put back in step with the registry before anything decodes
        # through it, and one a refresh brought back goes to whoever wanted it.
        # Reported at the end, with the load issues.
        repair = self._settle_formats(self._workspace.entries)
        self._repopulate_presets()
        # New code is a new chance: an entry that failed to open is unmarked, so
        # its next activation tries the reloaded plugins - and the one on screen
        # tries them now, since a refresh is usually aimed at exactly it.
        for failed in [e for e in self._workspace.entries if e.load_failure]:
            failed.load_failure = None
            self._files_panel.refresh_entry(failed)
        if entry is not None and (
            entry.doc is None or any(entry is moved for moved in repair.moved)
        ):
            # Shown afresh: the pickers, the view and the document all follow the
            # format the entry now has.
            self._on_current_entry_changed(entry)
        elif self._doc is not None and self._doc.is_tilemap and entry is not None:
            # Cells, bound tiles and palette in one read, under the binding.
            self._reload_tilemap(entry)
        elif self._doc is not None:
            # Re-decode the open file's sources through the new registry - via
            # the application paths, never commands: a plugin refresh isn't an
            # edit and must not pollute the undo history.
            self._apply_pixel_config(
                self._pixel_preset_id(),
                self._recorded_byte_position(),
                reload=entry is None or not entry.pixel_dirty,
            )
            # Only a palette with an external source can be re-decoded; a
            # generated default or a project-stored custom palette has no bytes
            # to re-read (its config points at an empty path).
            if self._palette_mode.has_source:
                result = self._reinterpret_palette()
                if result is not None:
                    loaded, cfg = result
                    self._apply_palette_state(
                        PaletteState(
                            cfg.interpret_preset_id,
                            self._palette_mode,
                            loaded.palette,
                            cfg,
                            loaded.ctx,
                            base_bytes=loaded.data,
                        )
                    )

        parts = ["Plugins refreshed"]
        if repair.restored:
            back = {item.wanted for item in repair.restored}
            parts.append(f"{counted(len(back), 'missing format')} restored")
        if self._doc is not None:
            parts.append("re-ran on current file")
        self.statusBar().showMessage("; ".join(parts) + ".")
        # Any plugin that failed the reload is a warning, surfaced modally.
        self._alert_plugin_issues()
        self._alert_missing_presets(repair.missing, repair.notes)

    def _settle_formats(self, entries: list[Entry]) -> PresetRepair:
        """Bring ``entries``' formats in step with the registry, documents and all.

        For entries that can disagree with it: all of them after a refresh, and
        the ones an undo or a paste has just put back, which kept the formats of
        the moment they left. The caller shows the current entry again if it is
        one that moved.
        """
        repair = repair_presets(entries, self._registry)
        moved = [entry for entry in repair.moved if entry.doc is not None]
        # The palettes first, for the graphics that mirror one; the maps last,
        # for the banks they draw from.
        for entry in sorted(
            moved,
            key=lambda e: (
                e.content_kind is ContentKind.TILEMAP,
                e.kind is not EntryKind.PALETTE,
            ),
        ):
            self._reread_moved(entry, repair)
        self._reresolve_bound_art(self._maps_drawing_from(moved))
        return repair

    def _reread_moved(self, entry: Entry, repair: PresetRepair) -> None:
        """Read ``entry`` again under the formats ``repair`` left it with.

        Unsaved edits ride across, as they do under a jump, except color edits
        that are splices in the format being left. On the way back to its own
        format such an entry stays on the stand-in, for a refresh after they are
        written or undone. On the way out there is nothing left to encode them
        with, so they are dropped and said; undo and redo still hold them.

        An entry that will not read is left for its next activation, which says
        why, unless it has edits: then its document stays.
        """
        previous = entry.doc
        assert previous is not None and entry.session is not None
        view = previous.view
        position = view.tile_offset * previous.bytes_per_tile + view.byte_nudge
        # Tile numbers, counted in the size of the format being left.
        entry.session.selected_tile = entry.session.selected_last = None
        entry.session.selection_slots = None
        edited = entry.pixel_dirty or entry.palette_dirty
        if not (
            self._reread_entry(entry, live=self._unsaved_cells(entry), quiet=True)
            and self._carry_unsaved(previous, entry)
        ):
            if edited:
                self._restore_document(entry, previous)
            else:
                self._workspace.drop_document(entry)
            return
        if not self._carry_palette_edits(previous, entry):
            restored = [item for item in repair.restored if item.entry is entry]
            if restored:
                self._restore_document(entry, previous)
                for item in restored:
                    stand_in_again(item)
                    repair.restored.remove(item)
                repair.notes.append(
                    f"{entry.name}: stays on the fallback format while it has unsaved "
                    "color changes. Write or undo them, then refresh again."
                )
                return
            self._workspace.set_palette_revision(entry, entry.palette_saved_revision)
            repair.notes.append(
                f"{entry.name}: its unsaved color changes were dropped with the "
                "format they were made in. Undo then Redo makes them again."
            )
        doc = entry.doc
        assert doc is not None
        if entry.kind is EntryKind.PALETTE:
            self._mirror_palette(entry)
        if (
            not doc.is_tilemap
            and doc.bytes_per_tile
            and not any(entry is placed for placed in repair.placed)
        ):
            offset, nudge = divmod(position, doc.bytes_per_tile)
            doc.view.tile_offset, doc.view.byte_nudge = offset, nudge

    def _carry_palette_edits(self, previous: Document, entry: Entry) -> bool:
        """Whether ``previous``'s unsaved colors are on ``entry``'s new document.

        A palette file's are in its bytes, which came across with the pixels and
        are decoded again here in the format it now has. Any other palette's are
        splices in the old format, so they only cross where that has not moved
        (:meth:`~...jumps.JumpsMixin._carry_unsaved`).
        """
        doc = entry.doc
        if doc is None:
            return True
        if entry.kind is EntryKind.PALETTE and entry.pixel_dirty and doc.bytes_per_tile:
            self._redecode_palette_entry(entry)
            return True
        if not entry.palette_dirty:
            return True
        return not previous.palette_edits or bool(doc.palette_edits)

    def _load_project_plugins(self, project_path: str | None) -> None:
        """Rebuild the registry for the project at ``project_path``.

        The ``plugins/`` folder beside a project file belongs to the project, so
        it is scanned as the project opens and dropped again when it closes -
        both ends go through here, and the registry an entry decodes through is
        never one from the project before. Called *before* the workspace is
        replaced: a restored entry may name a preset only the project provides,
        and showing it decodes immediately.

        Its code plugins pass the same trust gate as the user's own, so opening
        a project that carries one asks first (:mod:`celpix.plugins.trust`).
        """
        if self._reload_plugins is None:
            return
        self._swap_registry(project_path)
        self._repopulate_presets()
        self._alert_plugin_issues()

    def _swap_registry(self, project_path: str | None) -> None:
        """Rebuild the registry from disk and hand it to whatever holds its own.

        The one place both reloads replace it, so neither can leave a holder on
        the old one. The Files panel is that holder - the one widget keeping a
        reference rather than reading the window's live: its rows name each
        entry's container and which of the three tilemap layouts it holds, both
        off the registry, and this is a *different object* from the one it was
        built with. Left behind, a row reads a format that was removed or
        renamed as it was, and one a reload added as missing, while keeping the
        old plugins' code alive.
        """
        self._registry, self._plugin_issues = self._reload_plugins(project_path)
        self._files_panel.set_registry(self._registry)

    def _repopulate_presets(self) -> None:
        """Rebuild the preset combos from the (reloaded) registry, keeping the
        current selection when it still exists.

        The current entry's session is the selection where there is one: it has
        been settled against the registry, where a picker may hold a format that
        is gone.
        """
        entry = self._workspace.current
        session = entry.session if entry is not None and entry.doc else None
        # The pixel combo goes through the filter (a refresh keeps hidden formats
        # hidden and lets newly added ones through); the selection is preserved.
        self._fill_pixel_combo(
            session.pixel_preset_id if session else self._pixel_preset.currentData()
        )
        # Block signals so repopulating doesn't fire a reload per item; the
        # refresh does one explicit reload afterwards.
        with signals_blocked(self._palette_preset):
            fill_grouped(
                self._palette_preset,
                preset_rows(self._registry.presets(Stage.INTERPRET_PALETTE)),
                session.palette_preset_id
                if session
                else self._palette_preset.currentData(),
            )
        # The compression combo lists Decompress *plugins*, not presets, but
        # refreshes the same way (keep the selection when it survives the reload).
        with signals_blocked(self._compression):
            self._populate_compression(
                session.preview_compression_id
                if session
                else self._compression.currentData()
            )
        # And the swatch view's format picker, which lists the palette presets
        # a second time: same list, same rule.
        with signals_blocked(self._palette_view_preset):
            fill_grouped(
                self._palette_view_preset,
                preset_rows(self._registry.presets(Stage.INTERPRET_PALETTE)),
                session.palette_view_preset_id
                if session
                else self._palette_view_preset.currentData(),
            )
