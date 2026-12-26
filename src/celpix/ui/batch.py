"""Export and import a project's graphics with nobody at the screen.

``celpix --export DIR`` and ``--import DIR`` (:mod:`celpix.app`) do what File ▸
Export All as PNGs and the Files panel's Import from PNG… do, through the
window's own code: a :class:`BatchWindow` is built and never shown. What it
changes is only what needs a person. An alert is printed instead of shown, a
question is answered the way that changes nothing, and nothing is written to the
user's settings (``docs/design/export.md`` and ``import.md``, *From the command
line*).
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from unicodedata import normalize

from PySide6.QtCore import QEvent
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from celpix.core.capabilities import ContentKind
from celpix.core.errors import PipelineError
from celpix.plugins.trust import PendingCodePlugin
from celpix.project.standins import is_stood_in, wanted_id
from celpix.project.workspace import (
    Entry,
    EntryKind,
    EntrySession,
    PaletteSource,
    entry_notices,
    entry_palette_entry,
    entry_palette_path,
    exportable_entries,
    is_swatch_preset,
    missing_paths,
    unavailable,
)
from celpix.ui import export, render_bridge
from celpix.ui.main_window import MainWindow
from celpix.ui.main_window.transfer import load_problem


class PluginGate:
    """The trust question where nobody can answer it: a code plugin the user has
    not approved is declined and named, or with ``trust_all`` approved as
    clicking Yes would, and remembered the same way."""

    def __init__(self, trust_all: bool) -> None:
        self._trust_all = trust_all
        self.declined: set[str] = set()

    def __call__(
        self, pending: PendingCodePlugin, *, from_project: bool = False
    ) -> bool:
        if self._trust_all:
            return True
        path = str(pending.path)
        # Asked again at each registry rebuild, and opening a project is one.
        if path not in self.declined:
            self.declined.add(path)
            print(
                f"declined an untrusted code plugin: {path}\n"
                "  approve it in celPix, or re-run with --trust-plugins",
                file=sys.stderr,
            )
        return False


@dataclass
class ImportTally:
    """What a bulk import did with each entry, for the summary."""

    imported: list[tuple[str, str]] = field(default_factory=list)
    unchanged: int = 0
    skipped: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    absent: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class _Landed:
    """One image that went into its entry, and what the entry held then."""

    entry: Entry
    label: str
    message: str
    data: bytes


class BatchWindow(MainWindow):
    """A main window that never waits for a person and leaves no trace of itself
    in the user's settings. Not to be shown, or run under an event loop."""

    def __init__(self, **kwargs) -> None:  # noqa: ANN003 - MainWindow's own
        # Before the build, which already reports the plugins that broke.
        self.alerts: list[str] = []
        # The entries drawn through something other than what the project names,
        # and what is missing.
        self._fallbacks: dict[Entry, str] = {}
        super().__init__(**kwargs)

    # -- everything that would wait for a person ---------------------------
    def _alert(
        self,
        message: str,
        *,
        title: str = "celPix",
        detail: str = "",
        error: bool = False,
    ) -> None:
        self.alerts.append(message)
        print(f"{title}: {message}", file=sys.stderr)
        if detail:
            print(f"  {detail}", file=sys.stderr)

    def _confirm(self, message: str, **_kwargs) -> bool:  # noqa: ANN003
        print(f"celPix: answered no to: {message}", file=sys.stderr)
        return False

    def _ask_disk_reload(self, paths: list[str], unsaved: list[str]) -> bool:
        return False

    def _confirm_discard_project(self, action: str) -> bool:
        return not self._project_is_dirty()

    def _resolve_dirty_entries(self, consequence: str, **_kwargs) -> bool:  # noqa: ANN003
        return not self._workspace.dirty_entries()

    def _relocate_missing(self, *, prompt_summary: bool) -> None:
        for path in missing_paths(self._workspace):
            print(f"file not found: {path}", file=sys.stderr)

    def _remember_project(self, path: str) -> None:
        pass

    # -- what is drawn through a stand-in ----------------------------------
    def _restore_palette_source(self, entry: Entry, source: PaletteSource) -> bool:
        restored = super()._restore_palette_source(entry, source)
        if restored:
            self._fallbacks.pop(entry, None)
        else:
            self._fallbacks[entry] = "its palette could not be read"
        return restored

    def _stand_in(self, entry: Entry, seen: set[Entry] | None = None) -> str | None:
        """Why ``entry``'s picture is not the one its project describes, or None
        when it is.

        The window opens such an entry on a fallback - another format, the
        default palette, bytes left packed - and says so. Fitting an image to
        that picture would write wrong data, so an import asks this first. An
        entry is only as sound as everything it draws from.
        """
        seen = seen if seen is not None else set()
        if entry in seen:
            return None
        seen.add(entry)
        why = self._own_stand_in(entry)
        if why is not None:
            return why
        for source in self._draws_from(entry):
            why = self._stand_in(source, seen)
            if why is not None:
                return f"it draws from {source.name}: {why}"
        return None

    def _own_stand_in(self, entry: Entry) -> str | None:
        for holder, name in self._formats_drawn_by(entry):
            if is_stood_in(holder, name):
                return f"the format {wanted_id(holder, name)} is not installed"
        if entry in self._fallbacks:
            return self._fallbacks[entry]
        missing = entry.file_stages.resolve(self._registry).missing
        if missing:
            return f"the plugin {missing[0][1]} is not loaded"
        if entry.doc is None:
            # Not opened is only a problem once opening it was tried.
            return load_problem(entry) if unavailable(entry) else None
        if entry.doc.data_config.input_problems:
            return entry.doc.data_config.input_problems[0][1]
        if (error := self._palette_error(entry.doc)) is not None:
            return f"its palette did not decode: {error}"
        for note in entry_notices(entry):
            if note.report:  # a plugin that crashed and was worked around
                return note.summary
        return None

    def _formats_drawn_by(
        self, entry: Entry
    ) -> Iterator[tuple[Entry | EntrySession, str]]:
        """The format fields that decide ``entry``'s picture: a session keeps
        others for views it is not showing."""
        if entry.kind is EntryKind.PALETTE:
            yield entry, "palette_preset_id"
            return
        session = entry.session
        if session is not None and session.palette_mode.decodes_raw_bytes:
            yield session, "palette_preset_id"
        if entry.content_kind is ContentKind.TILEMAP:
            yield entry, "tilemap_preset_id"
        elif session is not None:
            yield session, "pixel_preset_id"
            if is_swatch_preset(session.pixel_preset_id, self._registry):
                yield session, "palette_view_preset_id"

    def _draws_from(self, entry: Entry) -> Iterator[Entry]:
        """The other entries ``entry``'s picture is made of."""
        yield from self._workspace.ancestors_of(entry)
        yield from (p.entry for p in entry.pieces if p.entry is not None)
        if entry.tile_source is not None and entry.tile_source.entry is not None:
            yield entry.tile_source.entry
        path = entry_palette_path(entry)
        palette = (
            self._workspace.find_palette(path) if path else entry_palette_entry(entry)
        )
        if palette is not None:
            yield palette

    # -- export ------------------------------------------------------------
    def export_all(self, folder: Path) -> bool:
        """Every exportable entry to ``folder``, reported a line each; True when
        all of them are there and drawn as the project says.

        A picture drawn through a stand-in is written, as the menu's export
        writes it, but counts as a failure: a script has to be able to tell it
        from the real one.
        """
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"cannot create {folder}: {exc}", file=sys.stderr)
            return False
        done = self._export_to_folder(exportable_entries(self._workspace), str(folder))
        wrong = 0
        for entry, path in done.written:
            print(f"wrote {path}")
            if (why := self._stand_in(entry)) is not None:
                wrong += 1
                print(f"not the real picture: {path}: {why}", file=sys.stderr)
        for entry, why in done.failed:
            print(f"failed: {entry.name}: {' '.join(why.split())}", file=sys.stderr)
        print(
            f"{len(done.written)} exported, {len(done.failed)} failed"
            + (f", {wrong} not drawn as the project says" if wrong else "")
        )
        return not (done.failed or wrong)

    # -- import ------------------------------------------------------------
    def import_all(self, folder: Path) -> bool:
        """Every changed image in ``folder`` back into its entry, then written to
        disk; True when nothing failed."""
        tally = ImportTally()
        # Everything is compared before anything is imported. Two entries can
        # show the same bytes, and once one of them has changed, the other's
        # untouched image differs too and would put the old pixels back.
        changed = self._changed_images(folder, tally)
        landed: list[_Landed] = []
        for entry, label, path in changed:
            self._import_one(entry, label, path, landed, tally)
        landed = self._still_there(landed, tally)
        self._write_landed(landed, tally)
        self._print_tally(tally)
        return not tally.failed

    def _changed_images(
        self, folder: Path, tally: ImportTally
    ) -> list[tuple[Entry, str, str]]:
        """The entries whose image in ``folder`` is not what an export would
        write now, each with its label and that image's path."""
        images = {
            normalize("NFC", p.name): p
            for p in sorted(folder.iterdir())
            if p.suffix.lower() == ".png" and p.is_file()
        }
        any_case = {name.casefold(): name for name in images}
        used: set[str] = set()
        changed: list[tuple[Entry, str, str]] = []
        for entry, base in self._export_names(exportable_entries(self._workspace)):
            name = f"{base}.png"
            if name not in images:
                name = any_case.get(name.casefold(), name)
            if name not in images:
                tally.absent += 1
                continue
            used.add(name)
            label = f"{entry.name} ({name})"
            if entry.content_kind is ContentKind.TILEMAP:
                # Its pixels are the bank's, and the bank is exported as an entry
                # of its own: importing both would have one undo the other.
                tally.skipped.append(f"{label}: a tilemap is not imported in bulk")
                continue
            path = str(images[name])
            try:
                same = self._matches_file(entry, path)
            except (PipelineError, OSError) as exc:
                tally.failed.append((label, str(exc)))
                continue
            if same:
                tally.unchanged += 1
            else:
                changed.append((entry, label, path))
        tally.ignored = [name for name in images if name not in used]
        return changed

    def _matches_file(self, entry: Entry, path: str) -> bool:
        """Whether the image at ``path`` is ``entry``'s own export, unedited.
        ``OSError`` when either cannot be read."""
        if entry.doc is None and not self._load_entry(entry, quiet=True):
            raise OSError(load_problem(entry))
        image = QImage(path)
        if image.isNull():
            raise OSError("not an image that can be read")
        assert entry.doc is not None
        return _same_picture(export.document_image(entry.doc, self._registry), image)

    def _import_one(
        self,
        entry: Entry,
        label: str,
        path: str,
        landed: list[_Landed],
        tally: ImportTally,
    ) -> None:
        """Import the image at ``path`` over ``entry``, or say why not."""

        def fail(why: str) -> None:
            tally.failed.append((label, why))

        if (why := self._stand_in(entry)) is not None:
            return fail(f"not imported: {why}")
        self._activate_entry(entry)
        if self._workspace.current is not entry or self._doc is None:
            return fail(load_problem(entry))
        if entry.kind is not EntryKind.COMPOSITE and not (
            self._doc.data_config.write_enabled
        ):
            return fail("view-only: a stage it reads through cannot write back")
        if not self._reads_back():
            return fail(
                "its view draws tiles through pinned palette rows or in another "
                "order, so its image cannot be read back tile for tile"
            )
        before = self._doc.pixel_data
        told = len(self.alerts)
        message = self._import_png_from_start(path)
        if message is None:
            return fail(
                self.alerts[-1]
                if len(self.alerts) > told
                else self.statusBar().currentMessage()
            )
        if self._doc.pixel_data == before:
            # A color the palette row does not hold can fit back to the pixel
            # that was there.
            tally.unchanged += 1
            print(f"{label}: nothing changed once fitted to its colors")
            return None
        landed.append(_Landed(entry, label, message, self._doc.pixel_data))
        return None

    def _reads_back(self) -> bool:
        """Whether importing the current entry's own export leaves its picture as
        it is.

        An export draws the file's own order and folds pinned palette rows into
        its indices; an import goes through the view and the active row. Where
        the two disagree, every tile nobody edited would be rewritten along with
        the edit. Tried for real and undone, so there is no second copy of the
        import's rules here to fall behind it.
        """
        assert self._doc is not None
        self._set_offset(0, 0)
        before = self._doc.pixel_data
        picture = export.document_image(self._doc, self._registry)
        incoming = self._fit_import_image(picture)
        if not incoming.tiles:
            return True  # nothing to draw, so nothing to get wrong
        self._paste_pixel_rect(self._offset, incoming, "import image")
        if self._doc.pixel_data == before:
            return True
        same = _same_picture(export.document_image(self._doc, self._registry), picture)
        self._undo_stack.undo()
        return same

    def _still_there(self, landed: list[_Landed], tally: ImportTally) -> list[_Landed]:
        """``landed`` without the images a later one over the same bytes
        replaced, which are failures: their edits are not what is saved."""
        kept = []
        for item in landed:
            entry = item.entry
            if (
                entry.doc is None and not self._load_entry(entry, quiet=True)
            ) or entry.doc.pixel_data != item.data:
                tally.failed.append(
                    (item.label, "another image over the same bytes replaced it")
                )
            else:
                kept.append(item)
        return kept

    def _write_landed(self, landed: list[_Landed], tally: ImportTally) -> None:
        """Write everything unsaved and sort ``landed`` by whether it got there.

        One entry at a time, as Write All does: each file is replaced whole or
        not at all, and a slice that cannot be written leaves the rest of its
        file's edits to go out without it.
        """
        touched = self._disk_state.changed()
        blocked = self._unsaved_on(touched)
        why: dict[Entry, str] = dict.fromkeys(
            blocked, "its file was changed on disk by another program meanwhile"
        )
        for entry in self._workspace.dirty_entries():
            # An earlier write of the same file may have carried this one.
            if entry in why or entry.doc is None or not entry.pixel_dirty:
                continue
            told = len(self.alerts)
            self._write_entry(entry)
            if entry.pixel_dirty:
                why[entry] = "; ".join(self.alerts[told:]) or "it could not be written"
        for item in landed:
            owners = (
                self._dirty_composite_pieces(item.entry)
                if item.entry.kind is EntryKind.COMPOSITE
                else [item.entry]
            )
            unsaved = [owner for owner in owners if owner.pixel_dirty]
            if unsaved:
                reason = why.get(unsaved[0], "it could not be written")
                tally.failed.append((item.label, f"not saved: {reason}"))
            else:
                tally.imported.append((item.label, item.message))

    def _print_tally(self, tally: ImportTally) -> None:
        for label, message in tally.imported:
            print(f"imported {label}: {message}")
        for line in tally.skipped:
            print(f"skipped {line}")
        for name in tally.ignored:
            print(f"ignored {name}: no entry exports under that name")
        for label, why in tally.failed:
            # On one line, whatever a pipeline error's own report runs to.
            print(f"failed: {label}: {' '.join(why.split())}", file=sys.stderr)
        print(
            f"{len(tally.imported)} imported, {tally.unchanged} unchanged, "
            f"{len(tally.skipped)} skipped, {len(tally.ignored)} ignored, "
            f"{len(tally.failed)} failed"
            + (f", {tally.absent} with no image here" if tally.absent else "")
        )


def _same_picture(ours: QImage, theirs: QImage) -> bool:
    """Whether two images hold the same pixels: the same colors, and where both
    are palette images the same indices, which a repeated color can hide.

    An editor that saved an indexed image as full color has kept the picture and
    lost the indices, so it is compared by color alone.
    """
    if render_bridge.argb_grid_from_image(ours) != render_bridge.argb_grid_from_image(
        theirs
    ):
        return False
    a = render_bridge.indexed_grid_from_image(ours)
    b = render_bridge.indexed_grid_from_image(theirs)
    return a is None or b is None or a[0] == b[0]


def run_batch(
    project: Path,
    work: Callable[[BatchWindow], bool],
    **window_args,  # noqa: ANN003 - MainWindow's keyword arguments
) -> int:
    """Open ``project`` in a window nobody sees, do ``work`` on it, and return
    the exit status: 0 only when it opened and nothing failed."""
    window = BatchWindow(**window_args)
    try:
        window.open_project(str(project))
        if window._project_path is None:
            return 1  # the reason has been printed
        return 0 if work(window) else 1
    finally:
        # Deleted rather than closed: closing stores the window layout.
        window.deleteLater()
        QApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
