"""Where the palette's colors come from, and how a change to that is committed.

The six load modes (:class:`~celpix.project.workspace.PaletteMode`) and their
loaders: a standalone ``.pal``, raw bytes at an offset in the entry's own pixel
file, raw bytes in **another open entry**, an emulator save state, the generated
default, and a Custom palette stored in the project.

Two rules run through it. Every gesture ends in :meth:`_commit_palette`, so a
palette change is always a before/after pair on the session stack and a failed
load can revert the dropdown instead of lying about the source. And a mode with
nowhere to write an edit - the generated default, a save state we never write
back - **forks to Custom** rather than failing, so the edit lands somewhere that
persists (``docs/design/palette-editing.md``).

Three of the six need more than a loader, and each has a module of its own beside
this one. Offset mode's address arithmetic - whose coordinates the number is in,
which address space it indexes, how far it may run - is
:mod:`~celpix.ui.main_window.palette_offset`. Entry mode's source, and where a
colour edit on somebody else's bytes lands, is
:mod:`~celpix.ui.main_window.palette_entry`. Registering a palette file in the
session and writing one back out, with the format bookkeeping that round trip
needs, is :mod:`~celpix.ui.main_window.palette_transfer`. All three still end
here, in the commit; what they are is the source, not the change to it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QFileDialog,
)

from celpix.core import emustate
from celpix.core.capabilities import ContentKind
from celpix.core.context import (
    KEY_PALETTE_ERROR,
    KEY_PALETTE_PRESET,
    PipelineContext,
    hint_info,
)
from celpix.core.document import Document
from celpix.core.errors import Pathway, PipelineError, Stage
from celpix.core.notices import warn
from celpix.core.palette import FULL_PALETTE_COUNT, MISSING_COLOR, Palette
from celpix.pipeline import pipeline
from celpix.pipeline.pathway import PathwayConfig
from celpix.plugins.base import FileRef
from celpix.plugins.detect import detect_container
from celpix.project import documents
from celpix.project.standins import (
    is_stood_in,
    land_format,
    set_format,
    usable_id,
    wanted_id,
)
from celpix.project.workspace import (
    Entry,
    EntrySession,
    FileStages,
    PaletteMode,
    PaletteSource,
    swatch_session_for,
)
from celpix.ui.undo_commands import (
    PaletteCommand,
    PaletteConsumerLink,
    PaletteState,
)
from celpix.ui.widgets import (
    select_combo_data,
    signals_blocked,
)

# The session's palette format before any real one has been chosen. RGB888 is
# the plainest, most widely understood encoding, and the right neutral basis for
# a Custom palette forked off the generated default - free ARGB colors with no
# console format behind them. The session default follows the last format
# actually selected from there (:meth:`PaletteSourceMixin._set_session_palette_format`).
# Suffixes that mean "this file is colors, not graphics" — what a dropped file
# is routed by. Deliberately short: a palette is just bytes read through a color
# format, so almost any file *can* hold one, and a long list would start claiming
# files the user meant as pixels. ".col" is the S-CG-CAD palette that ships
# beside the screen and panel files (``scgcad-formats.md``).
# ".tpl" is the one that carries its own color format in a header rather than
# leaving it to be guessed (:mod:`celpix.plugins.builtins.tpl_palette`).
PALETTE_EXTENSIONS = (".pal", ".col", ".tpl")

DEFAULT_SESSION_PALETTE_FORMAT = "preset.palette.rgb888"

# How many sentinel swatches an unreadable palette file opens on: one row of the
# grid - enough to read as "these are not your colors" without pretending to a
# length the file never gave us.
_ERROR_PALETTE_COUNT = 16


if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


class PaletteSourceMixin(_Host):
    """The palette's source: the six load modes, their loaders, and the commit.

    A slice of :class:`~celpix.ui.main_window.window.MainWindow`, not a
    standalone object: it reads and writes the window's own widgets and its
    single live ``_doc``. See the module docstring for what it owns, and the
    package docstring for why these are mixins.
    """

    # -- File-palette ownership --------------------------------------------
    # A File-mode palette is owned by its PALETTE entry, not by the graphic that
    # renders it: the entry holds the live colors, and a color edit dirties *it*
    # and writes back to the .pal. Graphics show the palette **by reference** — a
    # mirror kept on each graphic's own ``doc.palette`` (write-disabled, so a
    # graphic Write never touches the palette). See docs/design/palette-editing.md.
    def _linked_palette_entry(self) -> Entry | None:
        """The registered PALETTE entry backing the current File-mode palette."""
        if self._doc is None or self._palette_mode is not PaletteMode.FILE:
            return None
        path = self._doc.palette_config.source.path
        return self._workspace.find_palette(path) if path else None

    def _idle_palette(self) -> Palette:
        """The generated default, shown read-only when nothing at all is open.

        A dock with an empty grid reads as broken rather than idle, and the
        default palette is exactly what a file *would* open on, so it is what
        the panel sits on until something real arrives. Cached because the
        readout re-reads it on every refresh.
        """
        if self._idle_palette_cache is None:
            self._idle_palette_cache = self._fallback_palette()
        return self._idle_palette_cache

    def _shown_palette(self) -> Palette:
        """The colors the dock is showing, whatever is (or isn't) open.

        With a document open this is its palette. With none, it is the idle
        default, which no edit can reach, since a palette needs a document to
        be written back through. That split is the point of having two
        accessors: **reads** of what is on screen come through here, **writes**
        through :meth:`_palette_doc`, which is ``None`` exactly when nothing on
        screen can hold an edit. A palette file to be looked at on its own is
        *opened* — it is a document like any other
        (``docs/design/palette-editing.md`` §2).
        """
        doc = self._palette_doc()
        if doc is not None:
            return doc.palette
        return self._idle_palette()

    def _palette_doc(self) -> Document | None:
        """The document that *owns* the palette on screen.

        The linked PALETTE entry's document in File mode — so an edit, a format
        re-decode, or a save acts on the palette rather than the graphic — and the
        current graphic's own document in every other mode (offset lives in the
        graphic's bytes; custom/default in the graphic/project).
        """
        entry = self._linked_palette_entry()
        if entry is not None and entry.doc is not None:
            return entry.doc
        return self._doc

    def _palette_owner_entry(self) -> Entry | None:
        """Whose dirt a palette edit belongs to: the PALETTE entry in File mode,
        else the current graphics entry (offset writes the graphic's own bytes)."""
        entry = self._linked_palette_entry()
        return entry if entry is not None else self._workspace.current

    def _mirror_palette(self, palette_entry: Entry) -> None:
        """Copy a PALETTE entry's live colors onto every graphic that renders it.

        The palette entry owns the colors; each graphic shows them through its own
        ``doc.palette`` so the codec/rendering path is unchanged. One color edit
        therefore updates every open graphic using the file at once. The mirrored
        config is write-disabled: a graphic never writes the palette back (that is
        the palette entry's Write).
        """
        src = palette_entry.doc
        if src is None:
            return
        mirror_cfg = replace(src.palette_config, write_enabled=False)
        for entry in self._workspace.palette_render_targets(palette_entry.path):
            entry.doc.palette = src.palette
            entry.doc.palette_ctx = src.palette_ctx
            entry.doc.palette_config = mirror_cfg

    def _link_file_palette(self, graphics: Entry, path: str, preset_id: str) -> None:
        """Point ``graphics`` at the PALETTE entry for ``path``, loading it once.

        Registers the palette entry if the project never had one (a hand-authored
        or older file), builds its live document on first use, then mirrors the
        colors onto ``graphics``. There is no failure return: an unreadable file
        raises, which the caller (:meth:`_restore_palette_source`) catches and
        degrades to the default palette.

        A source's offset plays no part: a registered palette is read whole,
        and a run of it is a **slice** of the palette entry, applied through
        Entry mode like any other run of colour words
        (``docs/design/palette-editing.md`` §2).
        """
        assert graphics.doc is not None
        entry = self._workspace.find_palette(path)
        if entry is None:
            entry = self._workspace.add_palette(
                path, preset_id, self._detect_palette_container(path)
            )
        if entry.doc is None and not self._load_palette_entry(entry, quiet=True):
            raise OSError(f"cannot read {path}")
        assert entry.doc is not None
        graphics.doc.palette = entry.doc.palette
        graphics.doc.palette_ctx = entry.doc.palette_ctx
        graphics.doc.palette_config = replace(
            entry.doc.palette_config, write_enabled=False
        )
        graphics.missing_palette = None

    # -- reading a palette file ---------------------------------------------
    # The dock is never dead: with no document it shows the generated default,
    # read-only - every mode writes an edit back through a document, so with
    # none there is nowhere to put one - and the load modes that need a
    # document are disabled (_sync_palette_mode_items). A palette file to be
    # looked at is opened, like any entry.
    @staticmethod
    def _palette_error(doc: Document | None) -> str | None:
        """Why ``doc`` holds a placeholder palette, or None if it decoded.

        See :data:`~celpix.core.context.KEY_PALETTE_ERROR`: the presence of the
        key is what marks the colors on screen as ours rather than the file's.
        """
        if doc is None:
            return None
        value = doc.palette_ctx.get(KEY_PALETTE_ERROR)
        return value if isinstance(value, str) else None

    def _error_palette(
        self, cfg: PathwayConfig, exc: PipelineError
    ) -> tuple[pipeline.PaletteData, PathwayConfig]:
        """A stand-in for a palette file that won't decode under ``cfg``'s format.

        A ``.pal`` records nothing about its own encoding, so the format is a
        guess until the user says otherwise - and a wrong guess (512 bytes of
        two-byte colors read as three-byte ones) must not be a dead end. Refusing
        the load would leave nothing open, and so no palette on screen whose
        format could be corrected; it opens on a row of the magenta
        missing-colour sentinel instead, and the dock's Import as… dropdown
        re-reads the file under whatever format is named there.

        **Read-only.** These colors are ours, not the file's, and the bytes they
        would be encoded back into were never read - writing them would overwrite
        a palette we failed to understand. The reason rides on the context twice
        over: as a notice, so the files list marks the entry and its tooltip says
        why, and as :data:`~celpix.core.context.KEY_PALETTE_ERROR`, which the
        re-decode reads to hand writability back once the format is right.
        """
        ctx = PipelineContext()
        ctx.set(KEY_PALETTE_ERROR, str(exc))
        warn(
            ctx,
            f"Not readable as {cfg.interpret_preset_id}",
            f"{exc}\nPick the encoding in the palette dock's\nImport as… dropdown.",
            source="host",
        )
        return (
            pipeline.PaletteData(
                Palette([MISSING_COLOR] * _ERROR_PALETTE_COUNT), ctx, b""
            ),
            replace(cfg, write_enabled=False),
        )

    def _load_palette_entry(self, entry: Entry, *, quiet: bool = False) -> bool:
        """Read a PALETTE entry's file into its document — colours and swatches.

        Bracketed by :meth:`~...session.SessionMixin._attempt_load` here rather
        than only in ``_load_entry``, because this one is reached directly too
        (Open Swatches, a palette applied by history, a mirror after a write).
        """
        return self._attempt_load(
            entry, lambda: self._read_palette_entry(entry, quiet=quiet)
        )

    def _read_palette_entry(self, entry: Entry, *, quiet: bool) -> bool:
        """The body of :meth:`_load_palette_entry`.

        The one load behind every route to a palette file's document: opening
        it, applying it to a graphic (:meth:`_link_file_palette`), a project
        restore, a re-read after its container changed. False only when the
        bytes can't be read at all, which no format choice would fix; a decode
        failure opens on the error palette (:meth:`_error_palette`) so the
        format remains correctable. An unreadable file is marked on the entry
        like any other failed load (:meth:`~...session.SessionMixin._fail_load`);
        ``quiet`` leaves the report to a caller that has its own way of degrading.

        The document carries both halves of the same bytes. The **palette**
        half is what the dock edits and every File-mode graphic mirrors; the
        **pixel** half is the same colour words read through the swatch codec,
        which is what the canvas shows when the entry is opened, what a slice of
        it reads, and what a composite assembles
        (:meth:`_palette_entry_document`).
        """
        cfg = self._file_palette_config(
            entry.path,
            0,
            entry.palette_preset_id or self._palette_import_preset_id(),
            entry.file_stages,
        )
        try:
            loaded = pipeline.load_palette(cfg, self._registry)
        except PipelineError as exc:
            # A format the file itself disagrees with is the *likeliest* way to
            # land here, and it usually fails outright rather than subtly: a
            # 2-byte-entry palette read at three bytes an entry is not a whole
            # number of entries. So the stated format gets its chance before the
            # error palette does, or a file that says what it is would open on a
            # sentinel telling the user to work out what it is.
            retried = self._retry_on_stated_format(entry, cfg)
            if retried is None:
                loaded, cfg = self._error_palette(cfg, exc)
            else:
                loaded, cfg = retried
        except OSError as exc:
            return self._fail_load(entry, exc, quiet=quiet)
        else:
            loaded, cfg = self._apply_palette_preset_hint(entry, loaded, cfg)
        entry.doc = self._palette_entry_document(entry, loaded, cfg)
        return True

    def _palette_entry_document(
        self, entry: Entry, loaded: pipeline.PaletteData, cfg: PathwayConfig
    ) -> Document:
        """A PALETTE entry's document from its decoded colours.

        A pixel document over the same bytes read through the swatch codec, in
        the colour format the palette decoded with, and the decoded palette laid
        on it as the palette half — so ``doc.palette`` is what the dock edits and
        graphics mirror, and ``doc.pixel_data`` is what the canvas draws and a
        slice reads. **The bytes are the authority**: a colour edit lands in
        them (:meth:`~...color_editing.ColorEditingMixin._apply_color_edit`)
        and a byte edit re-decodes the colours
        (:meth:`~...palette_entry.PaletteEntryMixin._redecode_palette_entry`),
        which is celPix's *one region, one authority* rule with the palette
        pathway as the derived view (``docs/design/slices-and-parents.md``).

        Where the bytes will not read as swatches — an error palette, whose
        format the file disagrees with — the document keeps only the palette
        half (:meth:`Document.palette_only`): the file still applies to
        graphics through the sentinel, and the Format row is what fixes it.
        """
        session = swatch_session_for(entry, self._registry, self._palette_preset_id())
        # The dock's Format on this entry is the file's own format — the one the
        # colours just decoded with — and so is the swatch view's.
        wanted = wanted_id(entry, "palette_preset_id", cfg.interpret_preset_id)
        for field in ("palette_preset_id", "palette_view_preset_id"):
            set_format(session, field, wanted, cfg.interpret_preset_id)
        pixel_cfg = self._pixel_config(entry, session.pixel_preset_id)
        pending = entry.pending_view
        width = (
            pending.bitmap_width
            if pending is not None and pending.two_dimensional
            else 0
        )
        try:
            px = pipeline.load_pixel_data(pixel_cfg, self._registry, width)
        except PipelineError:
            doc = Document.palette_only(loaded.palette, cfg, loaded.ctx, loaded.data)
        else:
            doc = documents.pixel_document(entry, px, pixel_cfg)
            doc.palette = loaded.palette
            doc.palette_ctx = loaded.ctx
            doc.palette_config = cfg
            doc.palette_base_bytes = loaded.data
        entry.doc = doc
        self._apply_restored_state(entry)
        return doc

    def _adopt_palette_entry_format(self, entry: Entry, preset_id: str) -> None:
        """Make ``preset_id`` a PALETTE entry's colour format, from the swatch side.

        The toolbar's palette-format picker on an opened palette file names the
        format the file's colours are in — the same fact the dock's Format row
        and the entry's recorded codec state — so moving it re-decodes the
        palette half under the new format, from the bytes the swatches were
        just re-cut from, and stamps the entry the way the dock's own pick does
        (:meth:`_sync_palette_entry_format`). Applied in place, with no step of
        its own: the picker's command is the step, and this is what applying it
        means on a palette file. Every graphic mirroring the file follows.

        A format the bytes will not decode under lands as the **error palette**
        (:meth:`_error_palette`), exactly as it does on load: the swatches are
        already cut in it, so keeping the old colours would leave the two halves
        naming different formats — and the entry stamped with one its colours
        were never read in — with nothing on screen saying so. The error palette
        says so, is read-only, and hands writability back on the next pick that
        reads.
        """
        doc = entry.doc
        if doc is None or doc.bytes_per_tile == 0:
            return
        if doc.palette_config.interpret_preset_id != preset_id:
            cfg = replace(doc.palette_config, interpret_preset_id=preset_id)
            data = self._palette_entry_bytes(entry)
            probe = PathwayConfig(
                source=FileRef(entry.paths, data=data, data_base=0),
                interpret_preset_id=preset_id,
            )
            try:
                loaded = pipeline.load_palette(probe, self._registry)
            except PipelineError as exc:
                self._land_palette_entry_error(entry, cfg, exc)
            else:
                if self._palette_error(doc) is not None:
                    # Out of an error palette: the file is a real palette again,
                    # decoded from the bytes just read rather than the buffer.
                    doc.pixel_data = data
                    doc.palette_ctx = loaded.ctx
                    cfg = replace(cfg, write_enabled=True)
                doc.palette_config = cfg
                # The marks stay for the re-decode to judge: an edit the bytes
                # took is newer bytes there and gives way to them, while one
                # they never took — a swatch half with no write side, where the
                # edit lives on the palette half alone — is carried, or the
                # entry would read unsaved with nothing left to write.
                self._redecode_palette_entry(entry)
        if entry.palette_preset_id != preset_id:
            entry.palette_preset_id = preset_id
            self._files_panel.refresh_entry(entry)
        if self._linked_palette_entry() is entry:
            select_combo_data(self._palette_preset, preset_id)
            self._refresh_palette_dock()

    def _palette_entry_bytes(self, entry: Entry) -> bytes:
        """The bytes a format pick decodes a PALETTE entry's colours from.

        Its swatch half, edits and all — except on the way out of the error
        palette with no swatch edit pending, where the file is read again
        through the entry's own stages. The sentinel's colours are ours, so
        leaving it is the one decode that must not trust a buffer they could
        have been spliced into: decoded, they would hand back colours the file
        never held, writable.
        """
        doc = entry.doc
        assert doc is not None
        if self._palette_error(doc) is None or entry.pixel_dirty:
            return doc.pixel_data
        cfg = self._pixel_config(entry, doc.pixel_config.interpret_preset_id)
        try:
            return pipeline.load_pixel_data(cfg, self._registry, 0).data
        except (PipelineError, OSError):
            return doc.pixel_data

    def _land_palette_entry_error(
        self, entry: Entry, cfg: PathwayConfig, exc: PipelineError
    ) -> None:
        """Put the error palette for ``cfg``'s format on ``entry``'s palette half.

        Its sentinel colours are ours, not the file's, so no edit mark survives
        onto them: a carry would write a sentinel back, and the palette is
        read-only until a format reads anyway.
        """
        doc = entry.doc
        assert doc is not None
        loaded, doc.palette_config = self._error_palette(cfg, exc)
        doc.palette = loaded.palette
        doc.palette_ctx = loaded.ctx
        doc.palette_base_bytes = loaded.data
        doc.palette_edits = set()
        self._mirror_palette(entry)
        self._files_panel.refresh_entry(entry)
        self.statusBar().showMessage(
            f"{entry.name} is not readable as {cfg.interpret_preset_id}."
        )

    def _sync_palette_entry_swatches(
        self, entry: Entry, *, render: bool = True
    ) -> None:
        """Bring a PALETTE entry's swatch half up to date with its palette half.

        For the changes that move no bytes but change how they read — a Format
        pick, an undo through one, a state put back over a re-read document: the
        colour format the swatches are cut in follows the palette's, and the
        buffer is what the palette would write
        (:func:`~celpix.pipeline.pipeline.spliced_palette_bytes`), so an
        outstanding colour edit shows in its swatch. A colour edit itself takes
        the byte-landing route instead, which is what reaches the slices and
        composites over these bytes.

        A document with no swatch half yet — an error palette, whose format
        the file disagreed with — gets one here once its format reads, from a
        fresh read of the file: there were no bytes to have edited. The view is
        repainted only when this entry is the one on screen, and not at all under
        ``render=False``: a caller that lands more state and renders once it is
        whole (:meth:`_apply_palette_state`) would otherwise pay for a frame
        drawn from half of it.
        """
        doc = entry.doc
        if doc is None:
            return
        session = swatch_session_for(entry, self._registry, self._palette_preset_id())
        session.palette_view_preset_id = doc.palette_config.interpret_preset_id
        # An error palette's colours are sentinels, not the file's. Spliced in,
        # they would replace the swatch bytes — the file's own, and the only
        # copy a corrected format can be read back from — and a later Write
        # would put them on disk. So the swatches keep their bytes and are only
        # re-cut in the format the palette names.
        error = self._palette_error(doc) is not None
        try:
            cfg = self._pixel_config(entry, session.pixel_preset_id)
            if doc.bytes_per_tile == 0:
                px = pipeline.load_pixel_data(cfg, self._registry, 0)
                doc.pixel_base_bytes = px.data
                data = (
                    px.data
                    if error
                    else pipeline.spliced_palette_bytes(doc, self._registry)
                )
                if len(data) != len(px.data):
                    data = px.data
                px = pipeline.reinterpret_pixel_data(
                    data, px.ctx, cfg, self._registry, 0
                )
            else:
                data = (
                    doc.pixel_data
                    if error
                    else pipeline.spliced_palette_bytes(doc, self._registry)
                )
                px = pipeline.reinterpret_pixel_data(
                    data, doc.pixel_ctx, cfg, self._registry, 0
                )
        except PipelineError:
            return  # the palette half is right; the swatches wait for a format
        doc.pixel_data = px.data
        doc.bytes_per_tile = px.bytes_per_tile
        doc.tile_width = px.tile_width
        doc.tile_height = px.tile_height
        doc.pixel_config = cfg
        doc.pixel_ctx = px.ctx
        if entry is self._workspace.current:
            select_combo_data(self._palette_view_preset, session.palette_view_preset_id)
            if render:
                self._refresh_view()

    def _apply_palette_preset_hint(self, entry: Entry, loaded, cfg):  # noqa: ANN001
        """Adopt the color format the container read out of the file, if it says.

        The palette-side twin of
        :meth:`~celpix.ui.main_window.session.SessionMixin._apply_pixel_preset_hint`,
        and rarer for the reason :data:`KEY_PALETTE_PRESET` gives: a palette file
        almost never records its own encoding, so the format is normally the
        user's guess and nothing may overrule it. A ``TPL`` names the format in
        its header, and there the file is the better authority — read through the
        wrong one its colors are wrong but never *obviously* so, any bytes being
        some color.

        **Only where the format is still the import default.** That is what
        separates a value nobody chose from a deliberate pick: an entry is
        registered on whatever the dock's Import as… dropdown happens to be on,
        which is a setting about importing in general and not an answer about
        this file. Once the format differs from it, someone has said what they
        want and a stated header does not get to overrule them.
        """
        wanted = str(loaded.ctx.get(KEY_PALETTE_PRESET, "") or "")
        if not wanted or wanted == cfg.interpret_preset_id:
            return loaded, cfg
        adopted = self._adopt_stated_format(entry, cfg, wanted)
        # The header named something this build cannot read, or the format was
        # someone's own pick. What was already decoded stands - a stated format
        # is advice, not a reason to throw away a palette that came out fine.
        return adopted if adopted is not None else (loaded, cfg)

    def _retry_on_stated_format(self, entry: Entry, cfg):  # noqa: ANN001
        """Re-read ``entry`` in the format its container states, or None.

        Reached only from a decode that already failed, which is why the file is
        re-read rather than the hint taken off the failed load: a
        :class:`PipelineError` carries no context, and the container's own
        publication is exactly what is needed to know whether there is anything
        better to try. :func:`~celpix.pipeline.pipeline.inspect_container` runs
        the container stage alone, on a context of its own, and reports a failure
        instead of raising - so the worst case here is that nothing is stated and
        the caller falls through to the error palette as before.
        """
        report = pipeline.inspect_container(cfg, self._registry)
        label = hint_info(KEY_PALETTE_PRESET)[0]
        wanted = next(
            (row.value for row in report.hints if row.name == label),
            "",
        )
        if not wanted or wanted == cfg.interpret_preset_id:
            return None
        return self._adopt_stated_format(entry, cfg, wanted)

    def _adopt_stated_format(self, entry: Entry, cfg, wanted: str):  # noqa: ANN001
        """Re-read ``entry`` as ``wanted``, or None if that is not ours to do.

        The guard both callers share: **only a format nobody chose gives way.**
        An entry is registered on whatever the dock's Import as… dropdown happens
        to be on, which is a setting about importing in general rather than an
        answer about this file, so matching it means nothing has been decided
        here yet. Once the two differ, someone has said what they want and a
        stated header does not get to overrule them.
        """
        if cfg.interpret_preset_id != self._palette_import_preset_id():
            return None
        adopted = self._file_palette_config(entry.path, 0, wanted, entry.file_stages)
        try:
            regeared = pipeline.load_palette(adopted, self._registry)
        except (PipelineError, OSError):
            return None
        entry.palette_preset_id = wanted
        return regeared, adopted

    def _detect_palette_container(self, path: str) -> str:
        """The container a palette file at ``path`` should be read through.

        The same signature match a graphics file gets when it is opened, over the
        containers that frame a palette rather than the ones that frame graphics
        (:func:`~celpix.plugins.detect.frames_kind`) — so a ``.pal`` still lands on
        plain bytes and an authoring tool's palette lands on the format that
        knows where its colors stop. Correctable afterwards, like any detection.
        """
        return detect_container(self._registry, path, kind=ContentKind.PALETTE)

    def _file_palette_config(
        self, path: str, offset: int, preset_id: str, stages: FileStages
    ) -> PathwayConfig:
        """:func:`~celpix.project.documents.file_palette_config`."""
        return documents.file_palette_config(
            path, offset, preset_id, stages, self._registry
        )

    def _file_palette_colors(self, palette: Entry) -> list[int]:
        """The colors a removed file palette hands each graphic as a custom copy.

        Its live (possibly edited) colors when the palette is loaded; otherwise the
        file's own, read on demand; an empty list if even that fails, so a removal
        never dead-ends on an unreadable file.
        """
        if palette.doc is not None:
            return list(palette.doc.palette.colors)
        preset = palette.palette_preset_id or self._palette_preset_id()
        try:
            loaded = pipeline.load_palette(
                self._file_palette_config(palette.path, 0, preset, palette.file_stages),
                self._registry,
            )
        except (PipelineError, OSError):
            return []
        return list(loaded.palette.colors)

    def _convert_graphic_to_custom(
        self, entry: Entry, colors: list[int], preset_id: str
    ) -> None:
        """Re-home a graphic onto a Custom palette of ``colors`` - what removing a
        file palette leaves behind. This is a **project** change, not a graphic
        edit: only the record of which palette the graphic uses changes, so its
        pixel bytes and dirt are untouched (docs/design/palette-editing.md).
        """
        if entry.session is not None:
            entry.session.palette_mode = PaletteMode.CUSTOM
        entry.missing_palette = None
        # The colours are the project's now, so whatever entry they used to be
        # read out of is no longer this graphic's palette source.
        entry.palette_entry = None
        if entry.doc is not None:
            entry.doc.palette = Palette(list(colors))
            entry.doc.palette_config = self._placeholder_palette_config(preset_id)
            entry.doc.palette_base_bytes = b""
            entry.doc.palette_edits = set()
            entry.pending_palette = None
        else:
            # Never loaded: seed the custom colors as the restore a first load reads.
            entry.pending_palette = PaletteSource(colors=list(colors))

    def _relink_graphic_to_file_palette(self, link: PaletteConsumerLink) -> None:
        """Undo of :meth:`_convert_graphic_to_custom`: point the graphic back at the
        (restored) file palette, re-mirroring its colors when it is loaded."""
        entry = link.entry
        if entry.session is not None:
            entry.session.palette_mode = PaletteMode.FILE
        if link.loaded and entry.doc is not None:
            try:
                self._link_file_palette(entry, link.path, link.preset_id)
            except (PipelineError, OSError):
                # Runs inside an undo: a raise would leave the rest of the
                # consumers unlinked. The ordinary restore degrades instead - and
                # re-marks a file that has gone missing, which the conversion
                # this undoes had cleared.
                self._restore_palette_source(
                    entry, PaletteSource(path=link.path, offset=link.offset)
                )
        else:
            entry.pending_palette = PaletteSource(path=link.path, offset=link.offset)

    def _restore_palette_source(self, entry: Entry, source: PaletteSource) -> bool:
        """Load ``source`` onto ``entry``'s document palette; True on success.

        Shared by first-load restore and post-relocation reload. An external
        palette whose file is missing degrades **quietly**: the entry keeps its
        palette_mode for display, renders on the default palette, and stashes the
        source on ``missing_palette`` so Locate missing files can re-point it and
        save keeps the reference. Any other failure degrades to the default
        palette with an alert.
        """
        doc, session = entry.doc, entry.session
        assert doc is not None and session is not None
        if source.colors is not None:
            doc.palette = Palette(source.colors)
            entry.missing_palette = None
            return True
        if source.path is not None and not Path(source.path).exists():
            # The file moved: hold this mode on the default palette and remember
            # the source. No alert - the files-list highlight signals it instead.
            entry.missing_palette = source
            doc.palette = self._fallback_palette()
            return False
        if session.palette_mode is PaletteMode.ENTRY and self._palette_entry_gone(
            entry, source
        ):
            # A **closed** source is this mode's missing file, and degrades the
            # same way: the mode is kept for display, the colours fall back to
            # the generated palette, and the reference is stashed so the row
            # stays marked, a save goes on naming it, and undoing the close puts
            # the colours back (``docs/design/palette-editing.md``).
            entry.missing_palette = source
            entry.palette_entry = source.entry
            doc.palette = self._fallback_palette()
            return False
        try:
            if session.palette_mode is PaletteMode.FILE and source.path is not None:
                # A file palette is owned by its PALETTE entry; register/load it
                # and mirror onto this graphic rather than loading colours here.
                self._link_file_palette(entry, source.path, session.palette_preset_id)
                return True
            if session.palette_mode is PaletteMode.ENTRY:
                cfg = self._entry_palette_config(entry, source)
                entry.palette_entry = source.entry
            elif (
                session.palette_mode is PaletteMode.EMULATOR and source.path is not None
            ):
                # Re-detect the save state: the palette offset and the console's
                # codec are derived from the file, not carried in the project.
                _fmt, cfg = self._emulator_palette_config(source.path)
            elif source.path is not None:  # an external palette file
                cfg = PathwayConfig(
                    source=FileRef(source.path, offset=source.offset),
                    interpret_preset_id=session.palette_preset_id,
                )
            else:  # palette bytes at an offset in the entry's own coordinates
                ref, writable = self._offset_palette_source(
                    source.offset, session.palette_preset_id, entry=entry
                )
                if ref is None:
                    raise PipelineError(
                        Stage.CONTAINER,
                        Pathway.PALETTE,
                        "not enough data at the palette offset",
                        plugin=session.palette_preset_id,
                    )
                # Writable exactly as on the interactive Offset load: the bounded
                # ref confines Write to the palette's own bytes, and a reordered
                # source has no file bytes to confine it to.
                cfg = PathwayConfig(
                    source=ref,
                    interpret_preset_id=session.palette_preset_id,
                    write_enabled=writable,
                )
            loaded = pipeline.load_palette(cfg, self._registry)
            doc.palette, doc.palette_ctx = loaded.palette, loaded.ctx
            doc.palette_base_bytes, doc.palette_edits = loaded.data, set()
            doc.palette_config = cfg
            entry.missing_palette = None
            return True
        except (PipelineError, OSError, emustate.StateError) as exc:
            if isinstance(exc, PipelineError) and is_stood_in(
                session, "palette_preset_id"
            ):
                # The bytes do not read as the stand-in, which says nothing about
                # the format they are in: the source is kept for its return.
                entry.missing_palette = source
                doc.palette = self._fallback_palette()
                return False
            session.palette_mode = PaletteMode.DEFAULT
            entry.missing_palette = None
            self._alert(
                f"{entry.name}: palette not restored, using the default "
                f"palette instead.\n\n{exc}",
                title="celPix - palette",
            )
            return False

    def _open_palette(self) -> bool:
        """Load a palette from a separate file; ``False`` on cancel/failure so
        the mode dropdown can revert instead of lying about the source.

        With nothing open the file is registered and opened as a document of
        its own rather than applied to anything.
        """
        path, _ = QFileDialog.getOpenFileName(self, "Open palette")
        if not path:
            return False
        if self._doc is None:
            return self._open_palette_data(path)
        return self._apply_file_palette(
            path,
            preset_id=self._palette_preset_id(),
            label=f"load palette from {Path(path).name}",
            status=lambda n: f"Loaded {n} colors from {path}",
        )

    def _apply_file_palette(
        self,
        path: str,
        *,
        preset_id: str,
        label: str,
        status: Callable[[int], str],
    ) -> bool:
        """Register, load, and switch the graphic to the file palette at ``path``.

        The single path behind both the mode dropdown's *File* pick and a Palettes
        double-click. The file is registered in the Palettes list so it has a
        stable home (a no-op if already there); its live document is the source of
        truth, **reused** when it exists so unsaved edits survive a re-apply, and
        loaded from disk under ``preset_id`` only on first use. Then the graphic is
        switched to File mode pointing at it - one undoable palette change; a bad
        load reports and returns ``False`` so the mode dropdown can revert.
        """
        if self._doc is None:
            self.statusBar().showMessage("Open pixel data first.")
            return False
        # Registering the file and switching to it are one gesture: a macro, so
        # one Ctrl+Z takes both back rather than leaving a stray registration.
        registering = self._workspace.find_palette(path) is None
        if registering:
            self._undo_stack.beginMacro(label)
        try:
            return self._switch_to_file_palette(
                path, preset_id=preset_id, label=label, status=status
            )
        finally:
            if registering:
                self._undo_stack.endMacro()

    def _switch_to_file_palette(
        self,
        path: str,
        *,
        preset_id: str,
        label: str,
        status: Callable[[int], str],
    ) -> bool:
        """:meth:`_apply_file_palette`'s body, run inside its macro."""
        if self._workspace.find_palette(path) is None:
            # A new registration remembers the codec it is first read with.
            self._add_palette_file(path, preset_id=preset_id, quiet=True)
        entry = self._workspace.find_palette(path)
        assert entry is not None
        if entry.doc is not None:
            # Already live (maybe with unsaved edits): reuse rather than re-reading
            # the file, which would discard them. The entry owns the colors now.
            doc = entry.doc
            loaded = pipeline.PaletteData(
                doc.palette, doc.palette_ctx, doc.palette_base_bytes
            )
            cfg = doc.palette_config
            edits = frozenset(doc.palette_edits)
        else:
            # A file already registered decodes with the codec it remembers, as
            # its double-click does - not whatever the dropdown was on, which the
            # commit would then stamp onto the entry with nothing to undo it. A
            # file that will not decode opens on the error palette, so the
            # graphic renders the sentinel rather than the gesture being refused,
            # and the Format row re-reads it under the right encoding.
            if not self._load_palette_entry(entry):
                return False
            doc = entry.doc
            assert doc is not None
            loaded = pipeline.PaletteData(
                doc.palette, doc.palette_ctx, doc.palette_base_bytes
            )
            cfg = doc.palette_config
            edits = frozenset()
        error = self._palette_error(entry.doc)
        self._commit_palette(
            cfg,
            loaded,
            mode=PaletteMode.FILE,
            label=label,
            status=(
                f"{entry.name}: {error} - pick the encoding in the Format row"
                if error is not None
                else status(len(loaded.palette))
            ),
            edits=edits,
        )
        return True

    def _emulator_palette_config(
        self, path: str
    ) -> tuple[emustate.StateFormat, PathwayConfig]:
        """:func:`~celpix.project.documents.emulator_palette_config`."""
        return documents.emulator_palette_config(path, self._registry)

    def _open_emulator_state(self) -> bool:
        """Load a palette from an emulator save state; ``False`` on cancel/failure
        so the mode dropdown can revert instead of lying about the source."""
        if self._doc is None:
            self.statusBar().showMessage("Open pixel data first.")
            return False
        path, _ = QFileDialog.getOpenFileName(self, "Open emulator save state")
        if not path:
            return False
        try:
            fmt, cfg = self._emulator_palette_config(path)
        except emustate.StateError as exc:
            self._alert(str(exc), title="celPix - emulator state")
            return False
        except OSError as exc:
            self._alert(f"Cannot read {path}: {exc}", title="celPix - emulator state")
            return False
        return self._load_and_commit_palette(
            cfg,
            mode=PaletteMode.EMULATOR,
            label=f"load {fmt.console} palette from {fmt.name} state",
            status=lambda n: (
                f"Loaded {n} {fmt.console} colors from {fmt.name} state (view-only)"
            ),
        )

    # -- palette load modes ------------------------------------------------
    def _placeholder_palette_config(
        self, preset_id: str | None = None
    ) -> PathwayConfig:
        """The no-palette-loaded config: empty source, never written back.

        ``preset_id`` overrides the combo when loading a non-current entry,
        whose session may name a different palette format.
        """
        return PathwayConfig(
            source=FileRef(""),
            interpret_preset_id=preset_id or self._palette_preset_id(),
            write_enabled=False,
        )

    def _capture_palette_state(self) -> PaletteState:
        """Snapshot the palette pathway + selectors - an undo command's side.

        The preset comes from the document's config, not the format combo: in
        the combo's own change handler the widget has already moved, and only
        the config still holds the outgoing format (the _on_pixel_preset_change
        trick), so undo can restore the combo correctly.
        """
        doc = self._palette_doc()
        assert doc is not None
        entry = self._workspace.current
        shown = wanted = doc.palette_config.interpret_preset_id
        for holder in self._palette_format_holders():
            wanted = wanted_id(holder, "palette_preset_id", shown)
            if wanted != shown:
                break
        return PaletteState(
            preset_id=shown,
            stands_for=wanted if wanted != shown else "",
            mode=self._palette_mode,
            palette=doc.palette,
            config=doc.palette_config,
            ctx=doc.palette_ctx,
            base_bytes=doc.palette_base_bytes,
            edits=frozenset(doc.palette_edits),
            palette_row=self._palette_row.value(),
            source_entry=entry.palette_entry if entry is not None else None,
        )

    def _palette_format_holders(self) -> list[Entry | EntrySession]:
        """What records the format of the palette on screen: the current entry's
        session, and in File mode the palette's own entry."""
        entry, owner = self._workspace.current, self._linked_palette_entry()
        session = entry.session if entry is not None else None
        return [holder for holder in (session, owner) if holder is not None]

    def _land_palette_state(self, state: PaletteState) -> None:
        """Land a palette step, either direction, in the format it wants.

        A state is a snapshot, colors and all, so it is right as it stands while
        the registry answers for its format as it did at the capture. Where the
        format has since been installed or removed, the source is decoded again
        under the one there is now.
        """
        wanted = state.stands_for or state.preset_id
        used = usable_id("palette_preset_id", wanted, self._registry)
        moved = used != state.preset_id
        if moved:
            state = self._redecoded_state(state, used)
        self._apply_palette_state(state)
        for holder in self._palette_format_holders():
            land_format(holder, "palette_preset_id", wanted, self._registry)
        if not moved or not state.mode.has_source:
            return
        # From the source itself, whose window is cut in the format's own units.
        result = self._reinterpret_palette()
        if result is not None:
            loaded, config = result
            self._apply_palette_state(self._with_palette(state, loaded, config))

    def _redecoded_state(self, state: PaletteState, used: str) -> PaletteState:
        """``state`` with its colors read from its own bytes in ``used``.

        Never the old colors under the new format: a palette file's swatches take
        their bytes from the colors, so that pair would rewrite the file's.
        """
        config = replace(state.config, interpret_preset_id=used)
        state = replace(state, preset_id=used)
        if not state.mode.has_source:
            return replace(state, config=config)
        try:
            colors = pipeline.palette_entry_capacity(
                len(state.base_bytes), used, self._registry
            )
            length = pipeline.palette_read_bytes(colors, used, self._registry)
            data = state.base_bytes[:length]
            source = FileRef(state.config.source.paths, data=data, data_base=0)
            loaded = pipeline.load_palette(
                PathwayConfig(source=source, interpret_preset_id=used), self._registry
            )
        except PipelineError as exc:
            loaded, config = self._error_palette(config, exc)
        return self._with_palette(state, loaded, config)

    @staticmethod
    def _with_palette(
        state: PaletteState, loaded: pipeline.PaletteData, config: PathwayConfig
    ) -> PaletteState:
        """``state`` showing ``loaded``, with none of its unsaved color edits."""
        return replace(
            state,
            palette=loaded.palette,
            config=config,
            ctx=loaded.ctx,
            base_bytes=loaded.data,
            edits=frozenset(),
        )

    def _apply_palette_state(self, state: PaletteState) -> None:
        """Land a :class:`PaletteState` on the document and its widgets - the
        one application path for palette commands and plugin refreshes; never
        pushes, and stays silent (status messages belong to the gestures).

        In File mode the palette lives on its PALETTE entry and the graphic only
        mirrors it (:meth:`_apply_file_palette_state`); every other mode lands the
        colors straight on the current graphic's document.
        """
        assert self._doc is not None
        select_combo_data(self._palette_preset, state.preset_id)
        entry = self._workspace.current
        if entry is not None:
            # The binding an ENTRY palette is read through travels on the state,
            # so stepping back through a re-pick lands on the source that was
            # showing. Cleared for every other mode, where it would otherwise sit
            # on the entry naming a source nothing reads.
            entry.palette_entry = state.source_entry
            if state.source_entry is not None:
                entry.missing_palette = None
        if state.mode is PaletteMode.FILE:
            self._apply_file_palette_state(state)
        else:
            self._doc.palette = state.palette
            self._doc.palette_config = state.config
            self._doc.palette_ctx = state.ctx
            # The splice base travels with the colors: a fresh load resets it (no
            # entry is edited yet), and an undo restores whatever it was before.
            self._doc.palette_base_bytes = state.base_bytes
            self._doc.palette_edits = set(state.edits)
        self._set_palette_mode(state.mode)  # already signal-safe
        self._sync_palette_entry_format(state)
        if state.palette_row is not None:
            # Before the refresh, whose clamp holds it inside the palette just
            # landed; blocked, since this is a restore and not a Palette Row move.
            with signals_blocked(self._palette_row):
                self._palette_row.setValue(state.palette_row)
        self._refresh_view()

    def _apply_file_palette_state(self, state: PaletteState) -> None:
        """Land a File-mode state: the PALETTE entry owns it, the graphic mirrors.

        The palette entry's document is the source of truth for the colors, splice
        base and touched-entry set, so undo/redo restore *it* exactly; the graphic
        then shows those colors by reference. The entry is registered on the fly if
        the history predates its registration (a project without it).
        """
        assert self._doc is not None
        path = state.config.source.path
        entry = self._workspace.find_palette(path) if path else None
        if entry is None and path:
            entry = self._workspace.add_palette(
                path, state.preset_id, self._detect_palette_container(path)
            )
        if entry is None:
            return
        if entry.doc is None and not self._load_palette_entry(entry, quiet=True):
            # History holds the colours the file would not yield, so the entry
            # has a document after all - and is not a failed one.
            self._restore_document(
                entry,
                Document.palette_only(
                    state.palette, state.config, state.ctx, state.base_bytes
                ),
            )
        assert entry.doc is not None
        entry.doc.palette = state.palette
        entry.doc.palette_config = state.config
        entry.doc.palette_ctx = state.ctx
        entry.doc.palette_base_bytes = state.base_bytes
        entry.doc.palette_edits = set(state.edits)
        # The swatch half reads the same bytes in the same format, so it follows
        # the state — a Format pick, and the undo of one, re-cut the sheet. The
        # render is _apply_palette_state's, once the rest of the state is on.
        self._sync_palette_entry_swatches(entry, render=False)
        self._mirror_palette(entry)
        if self._doc is entry.doc:
            return  # the palette file itself is on screen: nothing mirrors it
        # Mid-switch the current graphic still names its old palette source, so it
        # isn't a render target yet; point it at the palette entry directly.
        self._doc.palette = entry.doc.palette
        self._doc.palette_ctx = entry.doc.palette_ctx
        self._doc.palette_config = replace(
            entry.doc.palette_config, write_enabled=False
        )

    def _sync_palette_entry_format(self, state: PaletteState) -> None:
        """Write a File-mode palette's format back onto its registered entry.

        A PALETTE entry's ``palette_preset_id`` is the codec its double-click
        decodes with, so re-picking the format dropdown while that file's colors
        are on screen has to update it - otherwise applying the file again would
        silently go back to the format it was registered with, undoing a choice
        the user just made.

        Hooked here, on the state-application path, rather than in the format
        combo's own handler: every palette change lands through here exactly
        once, so undo and redo re-stamp the entry along with the document
        instead of leaving it on the format of a change that was rolled back.
        Only File mode has a registered file behind it; the other modes read
        from the pixel file, a save state or the project, and none of those has
        an entry to record a format on.
        """
        if state.mode is not PaletteMode.FILE:
            return
        entry = self._workspace.find_palette(state.config.source.path)
        if entry is None or entry.palette_preset_id == state.preset_id:
            return
        entry.palette_preset_id = state.preset_id
        self._files_panel.refresh_entry(entry)  # its tooltip names the format

    def _commit_palette(
        self,
        cfg: PathwayConfig,
        loaded: pipeline.PaletteData,
        *,
        mode: PaletteMode,
        label: str,
        status: str | None = None,
        edits: frozenset[int] = frozenset(),
        source_entry: Entry | None = None,
    ) -> None:
        """Push one palette-source change (before→after) and optionally note it.

        The shared tail of every palette gesture - load-from-file, offset,
        emulator state, format re-decode, and back-to-default: snapshot the live
        palette as the undo *before*, land the freshly loaded palette + ``cfg``
        as the *after*, and report ``status`` for the user-initiated loads. Each
        caller keeps its own source-specific load and error reporting; only this
        uniform push/report is shared.

        The new state usually starts with **no edits** - its bytes are what is on
        disk, so a save has nothing to splice until a color changes. Re-applying an
        already-edited file palette passes its live ``edits`` so the switch doesn't
        forget which entries are outstanding.

        ``source_entry`` is the entry an ENTRY-mode palette was read from, and
        ``None`` for every other mode — which is what takes the binding *off* an
        entry whose palette has moved somewhere else.

        A commit that decodes raw bytes (a File/Offset/Emulator/Entry import, or a
        format re-decode) is a format being *chosen*, so it advances the session
        default the next Custom-from-default fork will inherit. Default and
        Custom commits carry no such choice and leave it alone. Only forward
        gestures reach here; undo/redo replay through _apply_palette_state, so
        the session default stays put when history is walked.
        """
        if mode.decodes_raw_bytes:
            self._set_session_palette_format(cfg.interpret_preset_id)
        before = self._capture_palette_state()
        after = PaletteState(
            cfg.interpret_preset_id,
            mode,
            loaded.palette,
            cfg,
            loaded.ctx,
            base_bytes=loaded.data,
            edits=edits,
            source_entry=source_entry,
        )
        # Re-committing the offset already in force, or re-applying the file the
        # graphic already shows, lands where it started: no step for that.
        if not _same_palette_state(before, after):
            self._push_command(
                PaletteCommand(
                    self, self._workspace.current, label, before=before, after=after
                )
            )
        if status:
            self.statusBar().showMessage(status)

    def _load_and_commit_palette(
        self,
        cfg: PathwayConfig,
        *,
        mode: PaletteMode,
        label: str,
        status: Callable[[int], str] | None = None,
        source_entry: Entry | None = None,
    ) -> bool:
        """Decode ``cfg``'s palette and land it as one undoable change.

        The shared tail of every palette-source gesture - open a file, read an
        offset, import a save state, apply a registered ``.pal``. Each of those
        differs only in how it *builds* the config; from there the load, the
        hard-stop report on failure, and the push are identical. ``False`` (with
        the failure already reported) lets the mode dropdown revert instead of
        lying about where the palette came from.

        ``status`` is called with the loaded color count - it isn't known until
        the load succeeds, and the message reads better with it.
        """
        try:
            loaded = pipeline.load_palette(cfg, self._registry)
        except PipelineError as exc:
            self._report(exc)
            return False
        self._commit_palette(
            cfg,
            loaded,
            mode=mode,
            label=label,
            status=status(len(loaded.palette)) if status is not None else None,
            source_entry=source_entry,
        )
        return True

    def _on_palette_mode_change(self) -> None:
        """Act on a user pick in the mode dropdown; revert the combo on failure.

        self._palette_mode still holds the OLD mode here (it is only updated by
        _set_palette_mode on success), so reverting is just re-syncing to it.
        """
        # Parsed back, not read as-is: PaletteMode is a str subclass, and Qt
        # stores item data by value - so currentData() hands back a plain str,
        # never the member. Every ``is`` comparison below depends on this.
        mode = PaletteMode.parse(self._palette_mode_combo.currentData())
        if mode is self._palette_mode or self._applying_undo:
            return
        if self._doc is None:
            # Nothing open: File opens a .pal as a document of its own. The rest
            # read out of (or write into) a document, and their dropdown items
            # are disabled (_sync_palette_mode_items), so this is only a
            # backstop.
            if mode is PaletteMode.FILE and self._open_palette():
                return
            self._set_palette_mode(self._palette_mode)
            return
        if mode is PaletteMode.DEFAULT:
            self._use_default_palette()
        elif mode is PaletteMode.FILE:
            if not self._open_palette():
                self._set_palette_mode(self._palette_mode)
        elif mode is PaletteMode.OFFSET:
            if not self._load_palette_at_offset(self._initial_palette_offset()):
                self._set_palette_mode(self._palette_mode)
        elif mode is PaletteMode.ENTRY:
            # Which entry has to be asked before anything can be read, so the
            # pick is part of choosing the mode rather than a state it lands in:
            # a cancelled pick reverts the dropdown, like a cancelled file open.
            source = self._pick_palette_entry()
            if source is None or not self._load_palette_from_entry(
                source, 0, self._seed_palette_format_from(source)
            ):
                self._set_palette_mode(self._palette_mode)
        elif mode is PaletteMode.EMULATOR:
            if not self._open_emulator_state():
                self._set_palette_mode(self._palette_mode)
        elif mode is PaletteMode.CUSTOM:
            # Picking Custom explicitly does what the first edit of an
            # uneditable palette does implicitly: take the colors on screen
            # into the project.
            self._fork_custom_palette()

    def _use_default_palette(self) -> None:
        """Back to the generated default palette (mode "default")."""
        assert self._doc is not None
        self._commit_palette(
            self._placeholder_palette_config(),
            # Generated, not read: no bytes behind it to splice into.
            pipeline.PaletteData(self._fallback_palette(), PipelineContext(), b""),
            mode=PaletteMode.DEFAULT,
            label="use default palette",
            status="Using the default palette.",
        )

    def _set_session_palette_format(self, preset_id: str) -> None:
        """Record ``preset_id`` as the session's default palette format.

        The sticky, global format a Custom-from-default fork inherits when it has
        none of its own. Advanced whenever a format is actually chosen - a
        File/Offset/Emulator import or a format re-decode (via _commit_palette),
        the format dropdown, and, in future, a ROM file hint. Global and
        session-lifetime, so it survives entry switches and is not part of any
        entry's saved session.
        """
        self._session_palette_format = preset_id

    def _fork_custom_palette(self) -> None:
        """Copy the palette on screen into a project-stored Custom one.

        The generated default and an emulator state have nowhere to write a
        color - one is computed from the pixel format, the other is a memory
        dump we never write back - so editing either forks here rather than
        failing, and the edit lands somewhere that persists: the ``.celpix``
        project (``docs/design/palette-editing.md``).

        A fork off the **default** also expands to a full 16 rows: the default
        is only ever generated at the current format's index space (16 colors
        at 4bpp), and a custom palette the user is going to edit should offer
        every palette row, not just the one the format happens to index.

        The Custom palette *carries* a color format (shown read-only in the
        dock). A fork off a source that decodes raw bytes keeps that source's
        format - the one on the live dropdown; a fork off the generated default
        has no format to inherit, so it takes the session default instead.
        """
        assert self._doc is not None
        palette = self._doc.palette
        from_default = self._palette_mode is PaletteMode.DEFAULT
        palette = (
            palette.resized(FULL_PALETTE_COUNT) if from_default else palette.copy()
        )
        preset_id = (
            self._session_palette_format if from_default else self._palette_preset_id()
        )
        self._commit_palette(
            # No file behind it: a custom palette is written by saving the
            # project, never by the palette pathway's Write - so no splice base.
            self._placeholder_palette_config(preset_id),
            pipeline.PaletteData(palette, PipelineContext(), b""),
            mode=PaletteMode.CUSTOM,
            label="create custom palette",
            status=(
                f"Custom palette created ({len(palette)} colors) - stored in "
                "the project, not written to a file."
            ),
        )

    def _reload_palette(self) -> None:
        """The palette combo changed: re-express the palette under the new format,
        as one undoable command (a failure reverts the combo).

        The raw-bytes modes re-decode their source. A Custom palette stores its
        colors verbatim and has no source to re-read, so the combo only *relabels*
        it - recording the target format without touching a color. The one-shot
        conversion is the separate Quantize button (:meth:`_quantize_custom_palette`).

        With nothing open the dock shows the read-only idle default, which has
        no format to change.
        """
        if self._applying_undo or self._doc is None:
            return
        if self._palette_mode is PaletteMode.CUSTOM:
            self._relabel_custom_format()
            return
        if not self._palette_mode.has_source:
            return
        before = self._capture_palette_state()
        result = self._reinterpret_palette()
        if result is None:
            # The load failed (reported): snap the combo back to the live format.
            select_combo_data(self._palette_preset, before.preset_id)
            return
        loaded, cfg = result
        entry = self._workspace.current
        self._commit_palette(
            cfg,
            loaded,
            mode=self._palette_mode,
            label="change palette format",
            # A re-decode moves nothing but the codec, so an ENTRY palette keeps
            # the source it was already reading.
            source_entry=entry.palette_entry if entry is not None else None,
        )

    def _relabel_custom_format(self) -> None:
        """Record a new target format on a Custom palette, colors untouched.

        A Custom palette holds ARGB verbatim, so a format is only a label here -
        the target the Quantize button snaps colors to, and what the dock shows.
        Committed (so it persists and undoes) but leaving every color exactly as
        it is; converting is the explicit Quantize gesture, not a side effect.
        """
        assert self._doc is not None
        preset_id = self._palette_preset_id()
        self._commit_palette(
            self._placeholder_palette_config(preset_id),
            pipeline.PaletteData(self._doc.palette, PipelineContext(), b""),
            mode=PaletteMode.CUSTOM,
            label="change palette format",
        )

    def _quantize_custom_palette(self) -> None:
        """Snap a Custom palette's stored colors onto the selected format's values.

        The explicit one-shot conversion behind the dock's Quantize button: each
        color is run through the format's round trip (BGR555 drops each channel's
        low bits, an indexed format snaps to its nearest hardware color), so the
        palette lands on values the format can actually hold. Stays Custom - the
        colors remain project-stored ARGB, now merely already-quantized. One
        undoable command; a codec that can't encode is reported and changes
        nothing.
        """
        if self._doc is None or self._palette_mode is not PaletteMode.CUSTOM:
            return
        preset_id = self._palette_preset_id()
        try:
            quantized = pipeline.quantize_palette(
                self._doc.palette, preset_id, self._registry
            )
        except PipelineError as exc:
            self._report(exc)
            return
        format_name = self._palette_preset.currentText()
        if quantized == self._doc.palette:
            # Every color already sits on a value the format can hold - nothing to
            # convert, so leave the undo stack alone rather than push a no-op step.
            self.statusBar().showMessage(
                f"All colors already fit {format_name}; nothing to quantize."
            )
            return
        self._commit_palette(
            self._placeholder_palette_config(preset_id),
            pipeline.PaletteData(quantized, PipelineContext(), b""),
            mode=PaletteMode.CUSTOM,
            label="quantize custom palette",
            status=f"Quantized {len(quantized)} colors to {format_name}.",
        )

    def _reinterpret_palette(
        self,
    ) -> tuple[pipeline.PaletteData, PathwayConfig] | None:
        """Decode the loaded palette source under the format combo's preset;
        ``None`` (reported) on failure, without touching the document.

        A **bounded** read window - Offset mode's length-limited ref - is
        re-floored for the new preset, since the new entry size need not divide
        the old window's byte length; the re-floor goes through the same source
        builder as the original load
        (:meth:`~...palette_offset.PaletteOffsetMixin._offset_palette_source`), so a
        buffer-backed window is re-cut from the owner's buffer with its base
        intact, not re-read from the file. An inline-data ref that is *not* an
        Offset window (an emulator state's extracted CGRAM) carries its own bytes
        and is re-floored over them. A whole palette file is unbounded and needs
        none. ``write_enabled`` carries over untouched: where a Save lands is the
        load mode's decision, not this re-decode's.
        """
        # In File mode the palette lives on its PALETTE entry, so re-decode *its*
        # bytes/config, not the graphic's mirror.
        pal_doc = self._palette_doc()
        assert pal_doc is not None
        old = pal_doc.palette_config
        source = old.source
        # A palette file's bytes are its document's, edits and all, so a
        # re-decode reads those rather than the file on disk — under the file's
        # own writable config all the same, which is what the state keeps.
        owner = self._linked_palette_entry()
        if (
            owner is not None
            and owner.doc is pal_doc
            and pal_doc.bytes_per_tile > 0
            and source.data is None
        ):
            cfg = replace(old, interpret_preset_id=self._palette_preset_id())
            probe = PathwayConfig(
                source=FileRef(
                    owner.paths, data=self._palette_entry_bytes(owner), data_base=0
                ),
                interpret_preset_id=cfg.interpret_preset_id,
            )
            try:
                loaded = pipeline.load_palette(probe, self._registry)
            except PipelineError as exc:
                self._report(exc)
                return None
            return loaded, replace(
                cfg,
                write_enabled=old.write_enabled
                or self._palette_error(pal_doc) is not None,
            )

        def refloored(build: Callable[[], FileRef | None]) -> FileRef | None:
            """Run a window builder, reporting its failures; None ends the redecode."""
            try:
                ref = build()
            except PipelineError as exc:
                self._report(exc)
                return None
            except OSError as exc:
                self._alert(
                    f"Cannot read {old.source.path}: {exc}", title="celPix - palette"
                )
                return None
            if ref is None:
                self._alert(
                    "Not enough data at the palette offset for this format.",
                    title="celPix - palette",
                )
            return ref

        offset = source.offset
        if self._palette_mode is PaletteMode.OFFSET:
            source = refloored(lambda: self._offset_palette_source(offset)[0])
            if source is None:
                return None
        elif self._palette_mode is PaletteMode.ENTRY:
            # Re-cut from the source entry rather than re-floored over the bytes
            # already on the ref: those are that entry's *whole* buffer, so the
            # inline path below would read a ROM's worth of colours. The builder
            # is the one the original load used, which caps the window at a full
            # palette and settles the source first.
            bound = self._entry_palette_target()
            if bound is None:
                self._alert(
                    "The entry this palette is read from is not open.",
                    title="celPix - palette",
                )
                return None
            source = refloored(lambda: self._entry_palette_source(bound, offset))
            if source is None:
                return None
        elif source.length is not None and source.data is None:
            path = source.path
            source = refloored(lambda: self._file_palette_source(path, offset))
            if source is None:
                return None
        elif source.data is not None:
            # Inline bytes (an emulator state's extracted palette RAM): re-floor
            # the byte length to a whole number of entries under the new format,
            # since the console's own entry size need not divide it. Reading past
            # what the extracted bytes hold makes no sense, so keep the data.
            #
            # Through the colour-count round trip rather than a modulo of the
            # entry size: a packed format holds several entries per read unit, so
            # the two only agree while that count is one — which is exactly the
            # assumption the other two source builders above already refuse to
            # make.
            fmt = self._palette_preset_id()
            try:
                colors = pipeline.palette_entry_capacity(
                    len(source.data) - source.offset, fmt, self._registry
                )
                length = pipeline.palette_read_bytes(colors, fmt, self._registry)
            except PipelineError as exc:
                self._report(exc)
                return None
            if length <= 0:
                self._alert(
                    "Not enough palette data for this format.",
                    title="celPix - palette",
                )
                return None
            source = FileRef(
                source.path, offset=source.offset, length=length, data=source.data
            )
        cfg = PathwayConfig(
            source=source,
            interpret_preset_id=self._palette_preset_id(),
            # An error palette is read-only because its colors aren't the file's
            # (:meth:`_error_palette`); re-decoding it is precisely the fix, so
            # writability comes back with the read rather than being inherited
            # from the failure.
            write_enabled=old.write_enabled or self._palette_error(pal_doc) is not None,
        )
        try:
            loaded = pipeline.load_palette(cfg, self._registry)
        except PipelineError as exc:
            self._report(exc)
            return None
        return loaded, cfg

    def _fallback_palette(self) -> Palette:
        """:func:`~celpix.project.documents.fallback_palette`."""
        return documents.fallback_palette()


def _same_palette_state(before: PaletteState, after: PaletteState) -> bool:
    """Whether a palette commit would land exactly where it starts.

    ``write_enabled`` is left out of the config comparison: a graphic showing a
    file palette holds a write-disabled mirror of the config its PALETTE entry
    owns, and the two describe the same source.
    """
    return (
        before.mode is after.mode
        and before.source_entry is after.source_entry
        and before.preset_id == after.preset_id
        and before.palette.colors == after.palette.colors
        and before.base_bytes == after.base_bytes
        and before.edits == after.edits
        and replace(before.config, write_enabled=True)
        == replace(after.config, write_enabled=True)
    )
