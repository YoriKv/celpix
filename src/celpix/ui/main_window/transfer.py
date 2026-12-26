"""Getting pictures in and out: PNG/raw export, PNG import, drag-and-drop.

Export renders an entry through its own codec and palette, and can act on an
entry that was never shown - the window loads it on demand. Import is the
reverse and shares the clipboard's pathway
(:mod:`celpix.pipeline.importer`), so an image is fitted to the active palette
row, cut into tiles and stamped as a block whether it came off disk or through a
paste. An indexed PNG additionally keeps its own indices where the row holds the
same colors at them. A tilemap takes an image as a pixel-mode
paste instead - a floating selection whose pixels land in the bound tiles.

Drag-and-drop lives here because a drop is a transfer too, and it decides *what
kind* of file arrived: a project replaces the workspace, a PNG is imported into
the graphic on screen, a ``.pal`` registers as a palette, anything else opens as
pixel data.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QDragEnterEvent,
    QDropEvent,
    QImage,
)
from PySide6.QtWidgets import (
    QFileDialog,
)

from celpix.core.capabilities import Capability, ContentKind
from celpix.core.errors import PipelineError
from celpix.pipeline import importer
from celpix.project import projectfile
from celpix.project.workspace import (
    Entry,
    EntryKind,
    Workspace,
    data_missing,
    entry_export_name,
    export_basename,
    exportable_entries,
    load_failed,
)
from celpix.ui import export, render_bridge
from celpix.ui.main_window.palette_source import PALETTE_EXTENSIONS
from celpix.ui.tools import EditMode
from celpix.ui.widgets import ask_save_path, counted, make_action

if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


@dataclass
class BulkExport:
    """What a bulk export did: each entry with the file it was written to, and
    each one that was not, with the reason."""

    written: list[tuple[Entry, str]] = field(default_factory=list)
    failed: list[tuple[Entry, str]] = field(default_factory=list)


def load_problem(entry: Entry) -> str:
    """Why ``entry`` has no document, in one line."""
    failure = load_failed(entry)
    if failure is not None:
        return failure.summary.split("\n", 1)[0]
    return f"file not found: {entry.path}" if data_missing(entry) else "not loaded"


class TransferMixin(_Host):
    """Image/raw export, PNG import, and drag-and-drop.

    A slice of :class:`~celpix.ui.main_window.window.MainWindow`, not a
    standalone object: it reads and writes the window's own widgets and its
    single live ``_doc``. See the module docstring for what it owns, and the
    package docstring for why these are mixins.
    """

    def _build_export_menu(self, file_menu) -> None:  # noqa: ANN001 - QMenu
        """File ▸ Export ▸ the export targets, rendered from the *current* view.

        Two single-entry exports (the current file or slice → one PNG or one raw
        binary), plus two bulk exports to a folder: every slice of the current
        file, or the whole project. The bulk exports deliberately skip a file that
        has slices - the slices are what's worth exporting - so a sliced file
        leaves as an image only when it is itself the current entry (the
        single-entry PNG). Enabled state depends on the current entry and the
        list contents, so it is refreshed each time the File menu opens.
        """
        export_menu = file_menu.addMenu("E&xport")

        self._export_png_action = make_action(
            self,
            "Export as &PNG…",
            lambda: self._export_png(self._workspace.current),
            menu=export_menu,
            tip="Export as an indexed PNG\nIndex 0 keeps its palette color",
        )
        self._export_raw_action = make_action(
            self,
            "Export &Raw…",
            lambda: self._export_raw(self._workspace.current),
            menu=export_menu,
            tip="Export decoded bytes as a raw binary",
        )

        export_menu.addSeparator()

        self._export_slices_action = make_action(
            self,
            "Export File's &Slices as PNGs…",
            lambda: self._export_file_slices(self._workspace.current),
            menu=export_menu,
            tip="Export each slice of this file as a PNG",
        )
        self._export_all_action = make_action(
            self,
            "Export &All as PNGs…",
            self._export_project,
            menu=export_menu,
            tip="Export every slice and unsliced file as a PNG",
        )

        # Enabled state tracks the current entry and the list, both of which move
        # without a menu rebuild - recompute it whenever the File menu opens.
        file_menu.aboutToShow.connect(self._sync_export_actions)

    def _sync_export_actions(self) -> None:
        """Enable each Export action for what the current state can produce."""
        current = self._workspace.current
        has_doc = current is not None and current.doc is not None
        self._export_png_action.setEnabled(has_doc)
        self._export_raw_action.setEnabled(has_doc)
        self._export_slices_action.setEnabled(
            current is not None
            and current.kind is EntryKind.FILE
            and bool(self._workspace.slices_of(current))
        )
        self._export_all_action.setEnabled(bool(exportable_entries(self._workspace)))
        self._sync_entry_scope()  # a veto that runs after every owner

    # -- drag & drop -------------------------------------------------------
    @staticmethod
    def _dropped_paths(event: QDragEnterEvent | QDropEvent) -> list[str]:
        """All local-file paths in a drag payload (empty when it has none)."""
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        return [path for url in mime.urls() if (path := url.toLocalFile())]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # Qt override
        # Only offer to accept when the drag carries local files; ignore otherwise
        # so the user gets accurate feedback (no drop cursor for non-file drags).
        if self._dropped_paths(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # Qt override
        paths = self._dropped_paths(event)
        if not paths:
            return
        event.acceptProposedAction()
        # A .celpix is a whole session, not a file to add: opening one *replaces*
        # the workspace, so it claims the entire drop rather than racing the other
        # files (anything loaded alongside would either be discarded by the replace
        # or silently land in the new project). First one wins; the rest are named
        # in the status bar so the drop doesn't fail quietly.
        project = next(
            (p for p in paths if p.lower().endswith(projectfile.PROJECT_EXTENSION)),
            None,
        )
        if project is not None:
            self._load_project(project)
            if len(paths) > 1:
                self.statusBar().showMessage(
                    f"Opened project {Path(project).name}; the other "
                    f"{len(paths) - 1} dropped file(s) were ignored."
                )
            return
        # A PNG isn't a binary to read graphics out of - there is nothing to
        # interpret it as - so dropping one *imports* it into the open graphic
        # instead of joining the list. It claims the drop for the same reason a
        # project does: an import lands at one anchor, so a second image could
        # only overwrite the first.
        image = next((p for p in paths if p.lower().endswith(".png")), None)
        if image is not None:
            self._import_dropped_png(image)
            if len(paths) > 1:
                self.statusBar().showMessage(
                    f"Imported {Path(image).name}; the other "
                    f"{len(paths) - 1} dropped file(s) were ignored."
                )
            return
        # Holding Ctrl says "ask me": detection is a guess from a signature and
        # a suffix, and this is how the user overrules it without going and
        # finding the matching menu entry for a file already in hand.
        #
        # Ctrl is also the platform's own drag-copy modifier, so it is already
        # held down for reasons of its own on some drags. That costs a prompt
        # that can be cancelled, which is the cheap direction to be wrong in.
        #
        # Every question is asked before anything opens, so the opens that follow
        # can run as one undo step without a prompt sitting in the middle of it.
        ask = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        opens: list[tuple[str, ContentKind | None]] = []
        for path in paths:
            if ask:
                kind = self._ask_content_kind(path)
                if kind is None:
                    continue  # cancelled: this one stays out, the rest still open
            elif path.lower().endswith(PALETTE_EXTENSIONS):
                # A palette suffix is palette data, not pixels - it lands in the
                # Palettes section (hold Ctrl, or use the dialog, to say otherwise).
                kind = ContentKind.PALETTE
            else:
                kind = None  # the container's own answer
            opens.append((path, kind))
        self._open_dropped(opens)

    def open_paths(self, opens: list[tuple[str, ContentKind | None]]) -> None:
        """Open each ``(path, kind)`` as a drop of those files would — the entry
        point for a caller outside the window (the command line). ``kind`` None
        leaves the container to answer (:meth:`_open_dropped`)."""
        self._open_dropped(opens)

    def _open_dropped(self, opens: list[tuple[str, ContentKind | None]]) -> None:
        """Open each dropped file as ``kind`` — every one becomes an entry, and
        the last is shown.

        One drop is one gesture, so the files it adds undo together. The macro
        is opened only when more than one row will really be added: an empty one
        still lands on the stack as a step that does nothing, and a macro round a
        single add is only a second name for it. Every *new* path pushes exactly
        one add (an open path is just shown), which is what makes counting them
        up front an honest answer.
        """
        new = {
            Workspace.path_key(path)
            for path, kind in opens
            if (
                self._workspace.find_palette(path)
                if kind is ContentKind.PALETTE
                else self._workspace.find_file(path)
            )
            is None
        }
        macro = len(new) > 1
        if macro:
            self._undo_stack.beginMacro(f"open {len(new)} files")
        try:
            for path, kind in opens:
                if kind is ContentKind.PALETTE:
                    self._open_palette_data(path)
                else:
                    self._load_pixel(path, content_kind=kind, inherit=True)
        finally:
            if macro:
                self._undo_stack.endMacro()

    # -- export --------------------------------------------------------------
    _PNG_FILTER = "PNG image (*.png)"
    _RAW_FILTER = "Raw binary (*.bin);;All files (*)"

    def _export_dir(self, entry: Entry | None = None) -> str:
        """The directory an export dialog opens in.

        When a project is loaded, exports default beside the **project file** (the
        session's home, and where the user is most likely gathering its output);
        otherwise the dialog opens on the entry's own folder. Only the directory
        is chosen here - the caller adds the suggested filename.
        """
        if self._project_path is not None:
            return str(Path(self._project_path).parent)
        if entry is not None:
            return str(Path(entry.path).parent)
        return ""

    def _ensure_entry_loaded(self, entry: Entry | None) -> bool:
        """True once ``entry`` holds a decoded document, loading it if needed.

        A single-entry export can name any entry in the list - from its context
        menu, one that was never activated and so has no document yet. Loading is
        entry-scoped (it doesn't disturb the current view), and a failure is
        reported with a modal: unlike a bulk run there is nothing else to
        summarize alongside it.
        """
        if entry is None:
            return False
        return entry.doc is not None or self._load_entry(entry)

    def _export_png(self, entry: Entry | None) -> None:
        """Export ``entry`` (the current one, or the one the files list named) as
        a single PNG.

        The entry is the *explicit* selection, so a file with slices is exported
        here even though the bulk exports skip it - choosing it alone is exactly
        the "unless explicitly selected" case."""
        if not self._ensure_entry_loaded(entry):
            return
        default = str(Path(self._export_dir(entry)) / f"{export_basename(entry)}.png")
        path = ask_save_path(self, "Export as PNG", default, self._PNG_FILTER, ".png")
        if path is None:
            return
        try:
            image = export.document_image(entry.doc, self._registry)
        except PipelineError as exc:
            self._report(exc)
            return
        try:
            export.save_png(image, path)
        except OSError:
            self._alert(f"Could not write {path}.", title="celPix - export")
        else:
            self.statusBar().showMessage(f"Exported {entry.name} to {path}.")

    def _export_raw(self, entry: Entry | None) -> None:
        """Export ``entry``'s decoded bytes as a raw binary."""
        if not self._ensure_entry_loaded(entry):
            return
        default = str(Path(self._export_dir(entry)) / f"{export_basename(entry)}.bin")
        path = ask_save_path(self, "Export Raw", default, self._RAW_FILTER, ".bin")
        if path is None:
            return
        try:
            export.save_raw(entry.doc, path)
        except OSError as exc:
            self._alert(f"Could not write {path}: {exc}", title="celPix - export")
            return
        self.statusBar().showMessage(
            f"Exported {len(export.raw_bytes(entry.doc))} bytes"
            f" of {entry.name} to {path}."
        )

    def _export_file_slices(self, entry: Entry | None) -> None:
        """Export every slice of ``entry``'s file as its own PNG into a folder.

        Nested slices included, under the bulk export's rule: a slice with
        slices of its own is the stream they were carved from, and they are what
        is exported in its place (:func:`~celpix.project.workspace.
        exportable_entries`).
        """
        if entry is None or entry.kind is not EntryKind.FILE:
            return
        ws = self._workspace
        slices = [
            e
            for e in ws.descendants_of(entry)
            if e.kind is EntryKind.SLICE and not ws.slices_of(e)
        ]
        if not slices:
            return
        folder = QFileDialog.getExistingDirectory(
            self, "Export slices to folder", self._export_dir(entry)
        )
        if folder:
            self._bulk_export(slices, folder)

    def _export_project(self) -> None:
        """File ▸ Export ▸ Export All as PNGs: the whole project → a folder.

        Renders every slice and every unsliced file; a file that has slices is
        skipped (its slices are what's worth exporting) - see
        :func:`~celpix.project.workspace.exportable_entries`."""
        entries = exportable_entries(self._workspace)
        if not entries:
            return
        folder = QFileDialog.getExistingDirectory(
            self, "Export project to folder", self._export_dir()
        )
        if folder:
            self._bulk_export(entries, folder)

    def _export_entries(self, entries: list[Entry], raw: bool) -> None:
        """Files list ▸ Export on a multi-row selection: each picked entry to a
        folder, as a PNG or a raw dump, named after its row.

        Named by :func:`~celpix.project.workspace.entry_export_name` rather than
        the parent-prefixed :func:`export_basename` the whole-file bulk exports
        use: these rows were picked by what the list calls them, so the files
        say the same. A picked file is exported even if it has slices - it was
        chosen explicitly, the same rule the single-entry export follows."""
        if not entries:
            return
        folder = QFileDialog.getExistingDirectory(
            self, "Export selection to folder", self._export_dir(entries[0])
        )
        if folder:
            self._bulk_export(entries, folder, raw=raw, name=entry_export_name)

    def _bulk_export(
        self,
        entries: list[Entry],
        folder: str,
        *,
        raw: bool = False,
        name: Callable[[Entry], str] = export_basename,
    ) -> None:
        """Export ``entries`` into ``folder`` (:meth:`_export_to_folder`) and say
        how it went: a count on the status bar, and every failure in one dialog at
        the end rather than a dialog per bad entry."""
        done = self._export_to_folder(entries, folder, raw=raw, name=name)
        noun = "file(s)" if raw else "image(s)"
        message = f"Exported {len(done.written)} {noun} to {folder}."
        if done.failed:
            message += f" {len(done.failed)} could not be exported."
        self.statusBar().showMessage(message)
        if done.failed:
            self._alert(
                f"{len(done.failed)} item(s) could not be exported: unreadable, or "
                "their codec failed.",
                title="celPix - export",
                detail="\n".join(entry.name for entry, _why in done.failed),
            )

    def _export_to_folder(
        self,
        entries: list[Entry],
        folder: str,
        *,
        raw: bool = False,
        name: Callable[[Entry], str] = export_basename,
    ) -> BulkExport:
        """Render each of ``entries`` to ``folder``/<name>.png - or, with ``raw``,
        dump its decoded bytes to ``folder``/<name>.bin - and return what
        happened, reporting nothing.

        Each entry is loaded quietly on demand - a never-activated one has no
        document yet."""
        done = BulkExport()
        for entry, base in self._export_names(entries, name):
            if entry.doc is None and not self._load_entry(entry, quiet=True):
                done.failed.append((entry, load_problem(entry)))
                continue
            path = str(Path(folder) / f"{base}{'.bin' if raw else '.png'}")
            try:
                if raw:
                    export.save_raw(entry.doc, path)
                else:
                    image = export.document_image(entry.doc, self._registry)
                    export.save_png(image, path)
            except (PipelineError, OSError) as exc:
                done.failed.append((entry, str(exc)))
            else:
                done.written.append((entry, path))
        return done

    @classmethod
    def _export_names(
        cls, entries: list[Entry], name: Callable[[Entry], str] = export_basename
    ) -> list[tuple[Entry, str]]:
        """Each of ``entries`` with the basename a bulk export gives it,
        de-duplicated within the run (two slices of one file can share a name).

        Settled for the whole list before anything is loaded, so an entry that
        fails still holds its name: a bulk import finds each entry's file by
        this same list, and a name that moved with what happened to load would
        put one entry's picture into another.
        """
        used: set[str] = set()
        return [
            (entry, cls._unique_export_name(name(entry), used)) for entry in entries
        ]

    @staticmethod
    def _unique_export_name(base: str, used: set[str]) -> str:
        """``base``, suffixed ``_2``/``_3``/… until it is unused; records it.

        Names differing only in case count as the same one, as they do on the
        Windows and macOS file systems, where the second would overwrite the
        first."""
        name = base
        counter = 2
        while name.casefold() in used:
            name = f"{base}_{counter}"
            counter += 1
        used.add(name.casefold())
        return name

    # -- image import --------------------------------------------------------
    _IMPORT_FILTER = "PNG image (*.png);;All files (*)"

    def _import_png_into(self, entry: Entry | None) -> None:
        """Files list ▸ Import from PNG…: an image over ``entry`` from its start.

        The entry becomes the current view first - the import is fitted to the
        palette, bit depth and arrangement the view is showing, and the result
        has to be visible and undoable in the same session as any other edit. The
        image then lands as a block anchored at tile 0, so the file reads back
        exactly as the picture looks. On a tilemap the image floats in at the
        map's top-left corner instead (:meth:`_float_import_png`).
        """
        if entry is None or not entry.kind.has_document:
            return
        if entry is not self._workspace.current:
            self._activate_entry(entry)
            if entry is not self._workspace.current:
                return  # load failed; _activate_entry has already reported it
        if self._doc is None:
            return
        # Refused before the file chooser: the files list offers this row whether
        # or not the entry can take an image, and a refusal that waits until a
        # file has been picked wastes the picking.
        if self._refuse_import():
            return
        path = self._choose_import_png()
        if path is None:
            return
        self._import_png_from_start(path)

    def _import_png_from_start(self, path: str) -> str | None:
        """Import ``path`` over the current entry from its first byte, returning
        what the status line says of it, or None when nothing landed."""
        assert self._doc is not None
        if self._doc.is_tilemap:
            # A map is always shown entire, so there is no view to move first.
            return self._float_import_png(path, (0, 0))
        # Read and checked before the view moves: the move is an undo step of its
        # own, and an import refused after it would leave that step behind with
        # nothing to show for it.
        incoming = self._read_import_png(path)
        if incoming is None:
            return None
        # The destination has to be on screen to land on it, and the move there
        # and the import are one gesture - one Ctrl+Z. Only a real move takes the
        # macro, since an empty one would still land on the stack as a step. The
        # byte nudge goes to 0 with the offset: an export starts at the first
        # byte, so an image laid on a shifted grid would not read back.
        moving = (self._offset, self._nudge) != (0, 0)
        if moving:
            self._undo_stack.beginMacro("import image")
        try:
            self._set_offset(0, 0)
            return self._land_import_png(self._offset, path, incoming)
        finally:
            if moving:
                self._undo_stack.endMacro()

    def _import_png_here(self) -> None:
        """Canvas ▸ Import from PNG…: an image over the selection's anchor."""
        if self._doc is None or self._refuse_import():
            return
        path = self._choose_import_png()
        if path is None:
            return
        self._import_png_here_from(path)

    def _import_png_here_from(self, path: str) -> None:
        """Import ``path`` where a paste would land it: stamped over the
        selection's anchor, or on a tilemap, floating over the view."""
        assert self._doc is not None
        if self._doc.is_tilemap:
            self._float_import_png(path)
        else:
            self._import_png_at(self._paste_anchor(), path)

    def _import_dropped_png(self, path: str) -> None:
        """A PNG dropped on the window, imported where the canvas menu would.

        With nothing open there is no view to fit the image to, so the drop is
        refused with the reason. Adding the PNG to the list instead would be a
        different gesture wearing the same drop: an import lands *into* the
        graphic on screen, it doesn't open one.
        """
        if self._doc is None:
            self.statusBar().showMessage(
                f"Open a file or slice first: {Path(path).name} is imported into "
                "the graphic on screen."
            )
            return
        self._import_png_here_from(path)

    def _choose_import_png(self) -> str | None:
        """Ask for the image to import; None if the dialog was cancelled."""
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import from PNG",
            self._export_dir(self._workspace.current),
            self._IMPORT_FILTER,
        )
        return path or None

    def _import_available(self) -> bool:
        """Whether an image can be brought into the document on screen.

        The kind's answer sharpened by the document's, as the brush's is: a
        tilemap imports by pasting pixels into its bound bank
        (:meth:`_float_import_png`), so a map with nothing bound has nowhere for
        them to go — the same answer :meth:`_pixel_edit_available` gives.
        """
        if self._doc is None or not self._can(Capability.IMPORT_IMAGE):
            return False
        return not self._doc.is_tilemap or self._pixel_edit_available()

    def _refuse_import(self) -> bool:
        """True — with the reason on the status bar — when an image cannot land.

        The check every import passes through, here rather than on the actions
        alone: **a drop is a gesture without a control**, so disabling
        ``_import_png_action`` leaves it ungated. The menu routes ask it before
        the file chooser as well as after; it reads only the document's state,
        which the chooser doesn't change, so a refusal is never shown twice.
        """
        if self._import_available():
            return False
        self.statusBar().showMessage(
            "This tilemap has no tile source to import into. Bind one first."
        )
        return True

    def _float_import_png(
        self, path: str, position: tuple[int, int] | None = None
    ) -> str | None:
        """Bring the image at ``path`` into a tilemap as pasted pixels.

        Exactly what copying the PNG and pasting it in pixel mode does: the image
        is fitted to the map's colours and arrives as a floating selection, to be
        dragged into place before it lands. Where it sets down, each pixel goes
        to whichever bank tile the cell under it names, as a brush's would
        (``docs/design/tilemap-entry.md`` §8.4). Stamping it as tiles, as a pixel
        entry's import does, would write the bank in *storage* order and ignore
        the cells entirely.

        Pixel mode is switched on first — a float lives only there — but only
        once the image has been read, so a refused import leaves the mode alone.
        ``position`` is the float's top-left; without one it arrives centred on
        the view, as a paste does. Returns what the status line says of it, or
        None when the image was refused.
        """
        assert self._doc is not None
        image = self._load_import_image(path)
        if image is None:
            return None
        if image.width() == 0 or image.height() == 0:
            self._say_nothing_to_import(path)
            return None
        region, report = self._fit_pixel_region(
            render_bridge.argb_grid_from_image(image)
        )
        self._set_edit_mode(EditMode.PIXEL)
        self._float_region(region, "import image", position)
        note = self._fit_note(report)
        message = (
            f"Imported {Path(path).name} as a floating selection"
            + (f" - {note}" if note else "")
            + ". Drag to place; Esc sets it down."
        )
        self.statusBar().showMessage(message)
        return message

    def _import_png_at(self, anchor: int, path: str) -> None:
        """Fit the image at ``path`` into this view and stamp it from ``anchor``.

        The same import pathway a cross-application paste uses: fitted to the
        active palette row (:meth:`_read_import_png`), cut on the tile grid in reading
        order, and stamped as the picture it shows - the view's arrangement
        decides which stored tile each cell of it lands in, as if the pixels
        had been painted by hand. Pixels the image doesn't cover - the
        remainder of an edge tile whose size isn't a whole number of tiles -
        keep whatever the file already holds.
        """
        incoming = self._read_import_png(path)
        if incoming is not None:
            self._land_import_png(anchor, path, incoming)

    def _read_import_png(self, path: str) -> importer.ImportedTiles | None:
        """The image at ``path`` fitted to this view, or None — with the reason
        already given — when it cannot be imported here at all.

        Every refusal an import can meet before it writes, apart from the one
        only the landing can know (no room at the anchor), so a caller that has
        its own step to take first can ask before taking it.
        """
        assert self._doc is not None
        image = self._load_import_image(path)
        if image is None:
            return None
        incoming = self._fit_import_image(image)
        if not incoming.tiles:
            self._say_nothing_to_import(path)
            return None
        return incoming

    def _fit_import_image(self, image: QImage) -> importer.ImportedTiles:
        """``image`` cut into this view's tiles and fitted to its colors.

        A palette image is fitted by index, so an exported sheet comes back onto
        the slots it left from even where the row repeats a color.
        """
        target = self._import_target()
        indexed = (
            None
            if target.direct_color
            else render_bridge.indexed_grid_from_image(image)
        )
        if indexed is None:
            return importer.import_argb(
                render_bridge.argb_grid_from_image(image), target
            )
        return importer.import_indexed_image(*indexed, target)

    def _load_import_image(self, path: str) -> QImage | None:
        """The image at ``path``, or None — with the reason already given — when
        this view refuses an import or the file is not an image.

        The refusals both import routes meet before either knows what the image
        holds; what counts as "no pixels" is each route's own, and it is said
        through :meth:`_say_nothing_to_import`.
        """
        if self._refuse_import():
            return None
        image = QImage(path)
        if image.isNull():
            self._alert(f"Could not read {path} as an image.", title="celPix - import")
            return None
        return image

    def _say_nothing_to_import(self, path: str) -> None:
        self.statusBar().showMessage(f"{Path(path).name} has no pixels to import.")

    def _land_import_png(
        self, anchor: int, path: str, incoming: importer.ImportedTiles
    ) -> str | None:
        """Stamp an image :meth:`_read_import_png` accepted from ``anchor``,
        report what landed, and return that report - None when nothing did."""
        written = self._paste_pixel_rect(anchor, incoming, "import image")
        if not written:
            self.statusBar().showMessage("Nothing imported - no room at this offset.")
            return None
        message = f"Imported {counted(written, 'tile')} from {Path(path).name}"
        if len(incoming.tiles) > written:
            clipped = len(incoming.tiles) - written
            message += f" ({clipped} clipped at the end of the data)"
        note = self._fit_note(incoming.report)
        message += f" - {note}." if note else "."
        self.statusBar().showMessage(message)
        return message
