"""The ``.celpix`` project file: save/load the workspace as JSON.

A project stores **references and settings, never the edited bytes** — the open
entries (files, slices, bookmarks, palette files), each one's session settings
and view state, and where its palette comes from
(``docs/design/project-format.md``). Writers emit
the current schema ``version``; readers are tolerant — unknown keys are
ignored, missing optional keys get defaults, and a broken *entry* degrades that
entry, never the whole load. Plain ``json`` + dataclass mapping, no pickle: a
shared project file is untrusted input and must never execute code.

Loading yields ready-to-adopt :class:`~celpix.project.workspace.Entry` objects
with their documents unloaded (lazy, as in a live session); view/palette state
rides on the entries' pending fields until first activation. The UI applies
the result with :meth:`~celpix.project.workspace.Workspace.replace`.

An older file is walked forward to the current schema first
(:mod:`celpix.project.migrations`), and the clipboard form of copied entries —
these same entry records plus the positions a paste resolves — is
:mod:`celpix.project.clipboard_payload`, re-exported here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from functools import lru_cache
from os import getcwd, listdir
from os.path import (
    abspath,
    basename,
    dirname,
    exists,
    isabs,
    join,
    normpath,
    relpath,
    sep,
    split,
)

from celpix.core.arrangement import BLOCK_ORDERS
from celpix.core.aspect import PixelAspect
from celpix.core.aspect import parse as parse_aspect
from celpix.core.capabilities import ContentKind
from celpix.core.document import ViewOptions
from celpix.core.font import HOLE, TEMPLATES, Glyph, glyphs_from_spec
from celpix.core.palette import format_argb
from celpix.core.paletteregions import PaletteRegion, PaletteRegions
from celpix.core.sprite import FRAME_ALIGN_X, FRAME_ALIGN_Y, FRAME_SIZE_MAX, FrameLayout
from celpix.core.tilemap import IndexAddressing
from celpix.core.tilerearrangement import TileRearrangement
from celpix.pipeline.pathway import DEFAULT_SLOT_FILL, SlotFill
from celpix.pipeline.pipeline import replace_file
from celpix.plugins.aliases import current_id
from celpix.plugins.base import (
    DEFAULT_PALETTE_PRESET,
    DEFAULT_PIXEL_PRESET,
    NO_COMPRESSION,
    NO_RESHAPE,
    RAW_CONTAINER,
)
from celpix.plugins.registry import Registry
from celpix.project.clipboard_payload import (
    CLIPBOARD_VERSION,
    CopiedEntry,
    entries_from_payload,
    entries_payload,
    inputs_from_payload,
    inputs_payload,
    payload_session,
)
from celpix.project.folders import ANCHOR_KINDS, folder_scope
from celpix.project.inputs import (
    Bindings,
    InputBinding,
    IntegerFromBytes,
    RegionBinding,
    prune_bindings,
)
from celpix.project.migrations import _migrated
from celpix.project.standins import wanted_id, wanted_place
from celpix.project.workspace import (
    CompositePiece,
    Entry,
    EntryKind,
    EntrySession,
    Folder,
    PaletteMode,
    PaletteSource,
    TileMode,
    TileSource,
    Workspace,
    can_compose,
    can_supply_palette,
    palette_source_for,
    path_exists,
    section_kind,
)

# The project file's public surface, with the clipboard form beside it: a copy
# is this module's own entry records plus positions
# (:mod:`celpix.project.clipboard_payload`), so a caller reaches both here.
__all__ = [
    "CLIPBOARD_VERSION",
    "PROJECT_EXTENSION",
    "PROJECT_VERSION",
    "CopiedEntry",
    "EntryDictMemo",
    "LoadedProject",
    "ProjectError",
    "SkippedEntry",
    "entries_from_payload",
    "entries_payload",
    "inputs_from_payload",
    "inputs_payload",
    "load_project",
    "payload_session",
    "project_dict",
    "save_project",
]

# A bump means "the schema changed shape", and every bump earns a migration in
# :data:`~celpix.project.migrations._MIGRATIONS`, so an older project opens as
# the file it would be if it had been written today. Key-level tolerance still
# covers everything a migration does not: unknown keys are ignored and missing
# ones take defaults. A *newer* file has no migration to run — the reader can
# only fall back on that tolerance, which is what the version buys the UI its
# warning for.
#
# Renamed plugin and preset **ids** are handled outside this number, and are
# translated at every version (:func:`_plugin_id`). They are not a schema
# detail: an id names what an entry was opened *with*, so a rename with no
# forwarding address resets that entry to pass-through, which reads as data
# loss. That mapping lives in `plugins/aliases.py`.
PROJECT_VERSION = 9
PROJECT_EXTENSION = ".celpix"

# The two alphabet presets celPix used to ship, by the id an older project names
# them with, as ``(chars, base)`` — the runs are :data:`~celpix.core.font.
# TEMPLATES` and have not changed. This is the whole of the alphabet's legacy
# read (:func:`_font_from`): the tables that were shipped survive as data, and a
# project naming one of them opens with its text still readable.
_LEGACY_PRESET_RUNS: dict[str, tuple[str, int]] = {
    "alphabet.ascii-upper": (TEMPLATES[0][2], TEMPLATES[0][1]),
    "alphabet.ascii": (TEMPLATES[1][2], TEMPLATES[1][1]),
}


class ProjectError(Exception):
    """The project file itself is unreadable (I/O, syntax, wrong shape).

    Per-entry problems never raise this — a broken entry is skipped or
    degraded so the rest of the project still loads.
    """


@dataclass(frozen=True)
class SkippedEntry:
    """A record of ``entries`` that could not be read as an entry."""

    #: Its index in the file's ``entries``, the number entry references use.
    position: int
    name: str | None
    reason: str


@dataclass
class LoadedProject:
    """A parsed project: adoptable entries plus what the reader saw.

    ``version`` is the file's own claim — the UI compares it against
    :data:`PROJECT_VERSION` to warn that saving a newer file will rewrite it
    at this version. An *older* claim needs no warning: it was migrated on the
    way in (:func:`_migrated`), and ``migrated_from`` names the version it came
    from so the UI can say the next save rewrites the file at the new one.
    """

    version: int
    entries: list[Entry]
    current: Entry | None
    #: The version the file was written at, when a migration ran; ``None`` when
    #: it was already current.
    migrated_from: int | None = None
    hidden_pixel_presets: set[str] = field(default_factory=set)
    #: The stored pixel shape, or ``None`` where the file names none — see
    #: :attr:`~celpix.project.workspace.Workspace.pixel_aspect` for why the two
    #: are different answers.
    pixel_aspect: PixelAspect | None = None
    #: Whether the entries' tile bases still count cells or tiles whatever
    #: their maps' indices count — true of every file from before version 7
    #: until :func:`~celpix.project.documents.count_bases_in_units` re-counts
    #: them in the index's unit. That needs the registry the migration has not
    #: got (:func:`~celpix.project.migrations._migrate_6_to_7`), so whoever
    #: opens the project calls it once its registry is final; it clears this,
    #: because a base already re-counted would be re-counted again as if it were
    #: still elements.
    bases_count_elements: bool = False
    #: The Files list's folders, with every member entry's
    #: :attr:`~celpix.project.workspace.Entry.folder` already set — what the
    #: window hands :meth:`~celpix.project.workspace.Workspace.replace`.
    folders: list[Folder] = field(default_factory=list)
    #: The records left out of :attr:`entries`. The next save writes the project
    #: without them, so whoever opens it has to say so.
    skipped: list[SkippedEntry] = field(default_factory=list)


# -- saving ----------------------------------------------------------------
def project_dict(
    ws: Workspace,
    path: str,
    registry: Registry | None = None,
    memo: EntryDictMemo | None = None,
) -> dict[str, object]:
    """The version-stamped JSON body ``ws`` would be saved as at ``path``.

    Split out of :func:`save_project` so the UI can also ask *what would be
    written* without writing it: comparing that against the document last
    written or loaded is what tells the user their project has unsaved changes.
    Stored paths are relative to ``path``'s directory, so the same workspace
    saved to two places is legitimately two different documents.

    ``registry`` is what a save prunes each entry's input bindings against
    (:func:`~celpix.project.inputs.prune_bindings`) — the plugins an entry no
    longer reads through, the keys a plugin no longer declares. Without one
    every binding is written, which is right for a caller with no registry to
    ask: nothing is lost, and the next save that has one tidies up.

    ``memo`` lets a caller that asks again and again — the window, after every
    edit — reuse the entries that have not changed since it last asked
    (:class:`EntryDictMemo`). The entry dicts in the result may then be shared
    with earlier results, so a caller must not mutate them.
    """
    base_dir = dirname(abspath(path))
    # Where each entry sits, by identity, for the two records that name another
    # entry (a tile binding, a composite's pieces). Built once rather than
    # searched per record: the window asks this function after every edit, and a
    # scan per binding makes that quadratic in the number of open entries -
    # which a project of a few hundred files feels as lag while typing.
    positions = {id(entry): i for i, entry in enumerate(ws.entries)}
    if memo is None:
        entries = [
            _entry_dict(entry, base_dir, positions, registry) for entry in ws.entries
        ]
    else:
        entries = memo.entry_dicts(ws.entries, base_dir, positions, registry)
    document: dict[str, object] = {
        "version": PROJECT_VERSION,
        "current": ws.entries.index(ws.current) if ws.current is not None else None,
        "entries": entries,
    }
    # A view-only project setting: which pixel codecs the dropdown lists. Sorted
    # so the serialized form is stable (the UI diffs documents to spot unsaved
    # changes); omitted entirely when nothing is hidden, keeping a default
    # project minimal.
    if ws.hidden_pixel_presets:
        document["hidden_pixel_presets"] = sorted(ws.hidden_pixel_presets)
    # The other project-wide view setting: the shape one pixel is drawn at. A
    # list of two, so the file says ``[1, 2]`` rather than a float nobody can read
    # back as a ratio. Omitted while nothing has answered, which is what keeps the
    # question open for a container's hint on the next load — and keeps every
    # project written before this existed byte-identical.
    if ws.pixel_aspect is not None:
        document["pixel_aspect"] = list(ws.pixel_aspect)
    # Omitted with no folders, so a project that never made one is unchanged.
    if ws.folders:
        folders = (
            _folders_list(ws, positions, registry)
            if memo is None
            else memo.folder_records(ws, positions, registry)
        )
        if folders:
            document["folders"] = folders
    return document


def _folders_list(
    ws: Workspace, positions: dict[int, int], registry: Registry | None
) -> list[dict[str, object]]:
    """The live folders as records, membership and all.

    Membership is written on the **folder** rather than on each entry, so an
    entry's own record never changes when a row is filed. Only what the list
    shows is written: a dormant folder (its anchor closed) and a membership that
    no longer fits its row are session state, and a reader could do nothing with
    either.
    """
    layout = ws.folder_layout_rows(registry)
    shown = [f for f in ws.folders if f in layout.container]
    index = {id(f): i for i, f in enumerate(shown)}
    records: list[dict[str, object]] = []
    for folder in shown:
        record: dict[str, object] = {"name": folder.name}
        if folder.section is not None:
            record["section"] = folder.section.value
        else:
            record["anchor"] = positions[id(folder.anchor)]
        if folder.parent is not None:
            record["parent"] = index[id(folder.parent)]
        members = layout.entries_in(folder)
        if members:
            record["entries"] = [positions[id(e)] for e in members]
        records.append(record)
    return records


class EntryDictMemo:
    """What :func:`_entry_dict` last answered for each entry, reused while the
    entry is unchanged.

    The window asks :func:`project_dict` after every edit to tell whether the
    project still matches its file, and a project of thousands of slices spends
    tens of milliseconds re-serialising entries the edit never touched. This
    keeps each entry's dict against a **key that changes whenever anything the
    dict is built from does**, so one ask rebuilds only what moved.

    The key is the entry's own attributes, shallowly, plus — expanded field by
    field, because they are mutable records changed in place — those of its
    ``session`` and ``pending_view``. A shallow key is sound because everything
    else the entry holds is either immutable (tuples, frozen records) or, like
    ``inputs`` and a :class:`~celpix.project.workspace.PaletteSource`, replaced
    rather than mutated (:func:`~celpix.project.inputs.with_bindings`); a change
    that broke that rule would go unseen here. A false miss — a revision bump,
    a selection moving — only costs a rebuild.

    An entry with a **loaded document** is always rebuilt: its view, palette
    config and custom colours live on the document and change in place under
    every gesture, and there are only ever as many as the session has opened.

    What the dicts share is checked once per ask and drops everything when it
    differs: the folder paths are relative to, the working directory a relative
    path resolves against, the registry bindings are pruned by, and every
    entry's position — which a dict naming another entry writes, so an add,
    remove or reorder rebuilds the lot.
    """

    def __init__(self) -> None:
        self._shared: tuple[str, str, dict[int, int]] | None = None
        self._registry: Registry | None = None
        # id(entry) -> (the entry, its key, its dict). The entry is held so an id
        # reused by a later object can never match a stale row.
        self._dicts: dict[int, tuple[Entry, tuple[object, ...], dict[str, object]]]
        self._dicts = {}
        # What the folder records were last built from, and the records.
        self._folders: tuple[tuple[object, ...], list[dict[str, object]]] | None
        self._folders = None

    def clear(self) -> None:
        """Forget everything — a closed project's entries are no longer held."""
        self._shared = None
        self._registry = None
        self._dicts = {}
        self._folders = None

    def folder_records(
        self, ws: Workspace, positions: dict[int, int], registry: Registry | None
    ) -> list[dict[str, object]]:
        """:func:`_folders_list`, reused while nothing it reads has changed.

        Building the records lays the whole list out, which resolves a path per
        entry — as much again as the entries cost with the memo, paid on every
        ask once a project has one folder. The key is everything the layout
        reads: the entries in order with what decides each one's parent and
        folder, and the folders in order with their names, scopes and parents.
        A **composite** adds the section it is filed under, asked outright,
        because that follows its pieces' formats rather than anything of its own.

        Entries and folders compare by identity and are held by the key, so an
        id reused by a later object can never match.
        """
        key = (
            registry,
            tuple(
                (
                    e,
                    e.kind,
                    e.path,
                    e.parent_kind,
                    e.parent_entry,
                    e.folder,
                    section_kind(e, registry)
                    if e.kind is EntryKind.COMPOSITE
                    else e.content_kind,
                )
                for e in ws.entries
            ),
            tuple((f, f.name, f.section, f.anchor, f.parent) for f in ws.folders),
        )
        if self._folders is None or self._folders[0] != key:
            self._folders = (key, _folders_list(ws, positions, registry))
        return self._folders[1]

    def entry_dicts(
        self,
        entries: list[Entry],
        base_dir: str,
        positions: dict[int, int],
        registry: Registry | None,
    ) -> list[dict[str, object]]:
        shared = (base_dir, getcwd(), positions)
        if shared != self._shared or registry is not self._registry:
            self._shared = (base_dir, getcwd(), dict(positions))
            self._registry = registry
            self._dicts = {}
        out: list[dict[str, object]] = []
        for entry in entries:
            if entry.doc is not None:
                out.append(_entry_dict(entry, base_dir, positions, registry))
                continue
            key = _memo_key(entry)
            row = self._dicts.get(id(entry))
            if row is None or row[0] is not entry or row[1] != key:
                row = (entry, key, _entry_dict(entry, base_dir, positions, registry))
                self._dicts[id(entry)] = row
            out.append(row[2])
        return out


def _memo_key(entry: Entry) -> tuple[object, ...]:
    """Everything :func:`_entry_dict` reads off a document-less ``entry``."""
    session, view = entry.session, entry.pending_view
    return (
        tuple(vars(entry).values()),
        tuple(vars(session).values()) if session is not None else None,
        tuple(vars(view).values()) if view is not None else None,
    )


def save_project(ws: Workspace, path: str, registry: Registry | None = None) -> None:
    """Serialize ``ws`` to ``path`` as a version-stamped ``.celpix`` document."""
    document = project_dict(ws, path, registry)
    # LF + trailing newline: projects are meant to live in version control.
    #
    # ``ensure_ascii=False`` because a font alphabet's run is whatever characters
    # the sheet draws, and a Japanese or Cyrillic font escaped to ``\uXXXX`` is a
    # wall nobody can read or review a diff of. The file is UTF-8 either way.
    #
    # Serialized and encoded whole before the file is touched, then moved over
    # it: a save that fails at any point leaves the previous project.
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    replace_file(path, text.encode("utf-8"))


_KIND_NAMES = {
    EntryKind.FILE: "file",
    EntryKind.SLICE: "slice",
    EntryKind.BOOKMARK: "bookmark",
    EntryKind.PALETTE: "palette",
    EntryKind.COMPOSITE: "composite",
}
# Derived, so the two directions of the mapping cannot disagree.
_KINDS_BY_NAME = {name: kind for kind, name in _KIND_NAMES.items()}


def _entry_dict(
    entry: Entry,
    base_dir: str | None,
    positions: dict[int, int],
    registry: Registry | None = None,
) -> dict[str, object]:
    data: dict[str, object] = {
        "kind": _KIND_NAMES[entry.kind],
        "name": entry.name,
    }
    # Every kind but a composite is named by a file. A composite is assembled out
    # of other entries and has none, and its ``path`` is ``""`` — which
    # :func:`_store_path` would relativise into a path to the project's own
    # folder, a plausible-looking string naming something that was never there.
    if entry.kind is not EntryKind.COMPOSITE:
        data["path"] = _store_path(entry.path, base_dir)
    # The rest of a region's files, when it has any — omitted for the ordinary
    # one-file entry, so nothing that predates multi-file regions changes shape.
    # Stored on a slice too, and not re-derived from its parent on load: a slice
    # is loaded before the workspace exists to look a parent up in, and its
    # offsets are meaningless against a different join.
    if entry.extra_paths:
        data["extra_paths"] = [_store_path(p, base_dir) for p in entry.extra_paths]
    # Only when it isn't the pass-through default, so the ordinary un-reshaped
    # entry adds nothing to the file — and so a project written before the
    # Reshape stage existed round-trips unchanged. Files, palettes and slices
    # alike: a reshape is a property of the region, whichever kind holds it.
    if entry.reshape_id != NO_RESHAPE:
        data["reshape_id"] = entry.reshape_id
    # A file that decompresses whole names its scheme the way a slice always
    # does (below); omitted on the pass-through, which every file was before a
    # file could carry one, so those projects round-trip unchanged.
    if entry.kind is EntryKind.FILE and entry.compression_id != NO_COMPRESSION:
        data["compression_id"] = entry.compression_id
    # Only when it isn't the plain-bytes default, so detection's usual answer
    # adds nothing to the file — and so a project written before containers
    # existed round-trips unchanged. A palette carries one for the same reason a
    # file does: its colours may stop before its bytes do, and which format says
    # where is the user's to correct.
    if entry.kind in (EntryKind.FILE, EntryKind.PALETTE):
        if entry.container_id != RAW_CONTAINER:
            data["container_id"] = entry.container_id
    if entry.kind in (EntryKind.SLICE, EntryKind.BOOKMARK):
        # Which kind of row the child was cut from. Only when it is not a file,
        # so every slice and bookmark any older project holds is written exactly
        # as before (:attr:`Entry.parent_kind`).
        if entry.parent_kind is not EntryKind.FILE:
            data["parent"] = _KIND_NAMES[entry.parent_kind]
        # A nested slice names its parent slice by position, the way a tile
        # binding names its bank: every slice of one file shares the path, so
        # nothing else can say which of them it was cut from. ``-1`` for one
        # whose parent is not in the list being written, which reads back as the
        # broken chain it is (:func:`_bind_slice_parents`).
        if entry.parent_kind is EntryKind.SLICE:
            parent = entry.parent_entry
            data["parent_index"] = (
                positions.get(id(parent), -1) if parent is not None else -1
            )
    if entry.kind is EntryKind.SLICE:
        data["slice_offset"] = entry.slice_offset
        data["slice_length"] = entry.slice_length
        # Only when set, so every other slice is written exactly as before. The
        # length above is still written: it is the last measurement, and what a
        # reader that does not know the key reads the slice with.
        if entry.match_parent:
            data["match_parent"] = True
        data["compression_id"] = entry.compression_id
        # Only when it isn't what an unstated one means, so a slice left on the
        # default — and every slice in every project written before the choice
        # existed — is written exactly as it was before.
        if entry.slot_fill is not DEFAULT_SLOT_FILL:
            data["slot_fill"] = entry.slot_fill.value
    elif entry.kind is EntryKind.BOOKMARK:
        data["offset"] = entry.slice_offset
    elif entry.kind is EntryKind.PALETTE:
        # The codec the palette file was last read with — applying the entry
        # later must decode the same way, whatever the dropdown says then.
        data["palette_preset_id"] = wanted_id(entry, "palette_preset_id")
    elif entry.kind is EntryKind.COMPOSITE:
        # The whole of what a composite is: an ordered list of other entries,
        # written as positions (``docs/design/composite-entry.md``). Its ``path``
        # above is ``""`` — it comes from no file — which is what the reader uses
        # to tell it apart from anything that does.
        data["pieces"] = _pieces_list(entry, positions)
    # What the bytes are, as opposed to how the entry is bounded above. Omitted
    # at the default so a pixel entry — every entry any older project holds,
    # palette files included — is written exactly as it was before tilemaps
    # existed.
    if entry.content_kind is not ContentKind.PIXELS:
        data["content_kind"] = entry.content_kind.value
    # Not gated on the content kind, unlike the binding below it: a tile bank's
    # pinned rows count from a base exactly as a map's cells do, so a pixel entry
    # has one to keep. Written only once the user has overruled what the file
    # said, so an entry reading in the rows its format states carries nothing —
    # and written even at 0, which is a deliberate answer against a format that
    # says 8 and not an absent one.
    if entry.palette_row_base is not None:
        data["palette_row_base"] = entry.palette_row_base
    # Not gated either, and for the mirror of that reason: this is a *font's*
    # answer, so it belongs to the pixel entry holding the tiles rather than to
    # any fontmap that reads them (`docs/design/fontmap-entry.md` §3).
    font = _font_dict(entry)
    if font:
        data["font"] = font
    if entry.content_kind is ContentKind.TILEMAP:
        if entry.tilemap_preset_id:
            data["tilemap_preset_id"] = wanted_id(entry, "tilemap_preset_id")
        source = entry.tile_source
        if source is not None and source.is_bound:
            data["tile_source"] = _tile_source_dict(source, positions)
        if entry.sprite_size_pair is not None:
            data["sprite_size_pair"] = list(entry.sprite_size_pair)
    # What the entry binds to the inputs its plugins declare — omitted when it
    # binds nothing, which is every entry of every format that carries its own
    # description in-line, so a project that never met one is byte-identical.
    inputs = _inputs_dict(entry, positions, registry)
    if inputs:
        data["inputs"] = inputs
    session = entry.session
    if session is not None:
        # The tile selection is deliberately absent: it is a transient pointer
        # at the work, not part of how the entry is set up, and persisting it
        # would make merely clicking around count as an unsaved project change.
        #
        # The formats are the ones the entry *wants*: while one is not installed
        # the session holds a stand-in, and writing that would lose the format.
        data["session"] = {
            "pixel_preset_id": wanted_id(session, "pixel_preset_id"),
            "palette_preset_id": wanted_id(session, "palette_preset_id"),
            "palette_mode": session.palette_mode.value,
            "compression_id": wanted_id(session, "preview_compression_id"),
        }
        # Only when picked: the swatch view's color format is the stage default
        # until someone chooses another, and a project that never opened the
        # view stays byte-identical to one written before it existed.
        swatch_format = wanted_id(session, "palette_view_preset_id")
        if swatch_format != DEFAULT_PALETTE_PRESET:
            data["session"]["palette_view_preset_id"] = swatch_format
    # A loaded document carries the live state; a never-activated entry may
    # still hold state a previous load restored into its pending fields.
    view = entry.doc.view if entry.doc is not None else entry.pending_view
    if view is not None:
        # No ``zoom``: it is an app-wide preference rather than the entry's, and
        # lives in QSettings (§7 of ``docs/design/project-format.md``). A project
        # written before that carries one, and it is read back as nothing - the
        # key simply stops being answered for.
        offset, nudge, palette_row = wanted_place(entry, view)
        data["view"] = {
            "columns": view.columns,
            "rows": view.rows,
            "palette_row": palette_row,
            "offset": offset,
            "byte_nudge": nudge,
            "block_columns": view.block_columns,
            "block_rows": view.block_rows,
            "block_order": view.block_order,
            "two_dimensional": view.two_dimensional,
            "bitmap_width": view.bitmap_width,
        }
        # Only a paged tilemap has an assembly, and only once something has chosen
        # one - so every other entry, and every project written before assemblies
        # existed, is byte-identical either way.
        if view.pages_across:
            data["view"]["pages_across"] = view.pages_across
        # Same rule, and the same reason it is safe to write unconditionally on
        # nothing: only a sprite map can turn it on, and it defaults off — so an
        # entry that never saw the box leaves the key out entirely.
        if view.show_all_frames:
            data["view"]["show_all_frames"] = True
        # The frame box and the origin mark on the same terms, field by field:
        # only a sprite map's Frame bar sets any of them, each defaults to the
        # reading every sheet had before the bar, and a project that never
        # touched it stays byte-identical.
        frame = view.frame
        if frame.width:
            data["view"]["frame_width"] = frame.width
        if frame.height:
            data["view"]["frame_height"] = frame.height
        if frame.align_x != "fit":
            data["view"]["frame_align_x"] = frame.align_x
        if frame.align_y != "fit":
            data["view"]["frame_align_y"] = frame.align_y
        if view.show_origin:
            data["view"]["show_origin"] = True
        # Same rule again: off by default and only a tilemap offers the box, so a
        # project that never asked for it is byte-identical.
        if view.transparent_zero:
            data["view"]["transparent_zero"] = True
        # Only a document that was actually rearranged carries the map, so an
        # ordinary project's file is unchanged by the feature existing. Each half
        # is written only if it holds something: a rearrangement that just turns
        # tiles has no positions to store, and one that just moves them no
        # orientations. The toggle rides along — on its own it says nothing.
        if not view.tile_rearrangement.is_identity():
            if view.tile_rearrangement.pairs:
                data["view"]["tile_rearrangement"] = [
                    list(p) for p in view.tile_rearrangement.pairs
                ]
            if view.tile_rearrangement.orientations:
                data["view"]["tile_orientations"] = [
                    list(o) for o in view.tile_rearrangement.orientations
                ]
            data["view"]["show_rearranged"] = view.show_rearranged
        # Same rule for pinned palette regions: written only when something is
        # pinned, so a project that never used the feature is byte-identical.
        # Spans are pixel runs in the document's own picture space (pixel 0 is its
        # first pixel), which is what makes them meaningful under a planar codec
        # where a byte is no run of pixels at all. The toggle that *shows* them
        # does not ride along, unlike show_rearranged: it is a local preference in
        # QSettings (``ui/main_window/palette_regions.py``).
        if not view.palette_regions.is_empty():
            data["view"]["palette_regions"] = [
                [r.start, r.length, r.row] for r in view.palette_regions.regions
            ]
    palette = palette_source_for(entry)
    if palette is not None:
        data["palette"] = _palette_dict(
            palette,
            base_dir,
            positions,
            session.palette_mode if session is not None else PaletteMode.DEFAULT,
        )
    return data


def _font_dict(entry: Entry) -> dict[str, object]:
    """``entry``'s font alphabet, or ``{}`` where it has nothing to say.

    Every key omitted at its default, the house rule, so a pixel entry nobody has
    used as a font — which is every entry any older project holds — writes no
    ``font`` key at all.

    The run is trimmed of trailing holes because they say nothing: a hole is what
    keeps the letters *after* it on the right tiles, and there are none after the
    last one. Interior holes stay, and have to.
    """
    data: dict[str, object] = {}
    if entry.use_as_font:
        data["use"] = True
    if entry.font_base:
        data["base"] = entry.font_base
    if entry.font_prepend:
        data["prepend"] = entry.font_prepend
    if entry.font_append:
        data["append"] = entry.font_append
    chars = entry.font_chars.rstrip(HOLE)
    if chars:
        data["chars"] = chars
    if entry.font_codes:
        data["codes"] = [_glyph_dict(glyph) for glyph in entry.font_codes]
    return data


def _glyph_dict(glyph: Glyph) -> dict[str, object]:
    """One named code, written the way it is meant: a character or a command.

    A character spells itself and says nothing else, so it is ``text`` alone —
    including a **dictionary** code, which spells several of them and is still
    only its spelling: ``dict`` is what having more than one character *is*
    (:class:`~celpix.core.font.GlyphRole`), so writing the role beside it would
    be a second copy of a fact the ``text`` already carries, free to disagree
    with it. A command carries a ``name`` — what the string holds inside its
    brackets — its ``role``, a ``description`` where the author wrote one, and
    ``params`` where it swallows cells after itself. Split by role rather than
    written uniformly because the two fields are different promises: ``text`` is
    what a tile *draws*, ``name`` is what a reader *types*.
    """
    if glyph.spells:
        return {"code": glyph.code, "text": glyph.text}
    data: dict[str, object] = {
        "code": glyph.code,
        "name": glyph.text,
        "role": glyph.role.value,
    }
    if glyph.description:
        data["description"] = glyph.description
    if glyph.params:
        data["params"] = glyph.params
    return data


def _palette_dict(
    palette: PaletteSource,
    base_dir: str | None,
    positions: dict[int, int],
    mode: PaletteMode,
) -> dict[str, object]:
    """One entry's palette source as JSON — the shape its mode reads.

    The **entry** shape is the one that needs ``positions`` and ``mode``: a
    palette read out of another entry's bytes holds that entry itself, and a file
    cannot name an object, so this is where it becomes a position and
    :func:`_bind_palette_entries` is where it becomes an object again — the same
    two-places rule :func:`_tile_source_dict` states, for the same reason.
    ``-1`` for a source no longer in the list, which round-trips to the default
    palette rather than to whatever now sits at a stale index.
    """
    if palette.colors is not None:
        return {"colors": [format_argb(color) for color in palette.colors]}
    if palette.path is not None:
        return {"path": _store_path(palette.path, base_dir), "offset": palette.offset}
    if palette.entry is not None or mode is PaletteMode.ENTRY:
        # The mode as well as the object, so an entry whose source could not be
        # resolved still writes the shape its mode reads. Left to the object
        # alone it would write a bare ``offset``, which the next load takes for
        # an offset into this entry's own file.
        return {"entry": positions.get(id(palette.entry), -1), "offset": palette.offset}
    return {"offset": palette.offset}


# -- loading ---------------------------------------------------------------
def load_project(path: str) -> LoadedProject:
    """Parse ``path`` into adoptable entries; :class:`ProjectError` if the
    file itself can't be read as a project."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise ProjectError(f"Cannot read {path}: {exc}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ProjectError(f"Not a celPix project: {path} ({exc})") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
        raise ProjectError(f"Not a celPix project: {path}")

    # Before anything reads a key: every parser below is written against the
    # current schema, so an older file is walked forward first and the rest of
    # this function never learns there was more than one spelling.
    data, migrated_from = _migrated(data)

    base_dir = dirname(abspath(path))
    # Parse positionally (None for a skipped entry) so the stored `current`
    # index still names the right entry when earlier ones were dropped.
    parsed: list[Entry | None] = []
    skipped: list[SkippedEntry] = []
    for position, raw in enumerate(data.get("entries", [])):
        try:
            parsed.append(_entry_from_dict(raw, base_dir))
        except Exception as exc:  # noqa: BLE001 — a garbage entry degrades, never aborts
            parsed.append(None)
            name = raw.get("name") if isinstance(raw, dict) else None
            skipped.append(
                SkippedEntry(
                    position,
                    name if isinstance(name, str) and name else None,
                    str(exc) or type(exc).__name__,
                )
            )
    _bind_slice_parents(data.get("entries", []), parsed)
    _bind_tile_sources(data.get("entries", []), parsed)
    # After the bindings and for the same reason: both turn a stored position
    # back into an object, and both can only do it once every entry exists.
    _bind_composite_pieces(data.get("entries", []), parsed)
    _bind_palette_entries(data.get("entries", []), parsed)
    _bind_inputs(data.get("entries", []), parsed)
    folders = _folders_from(data.get("folders"), parsed)
    index = _int(data.get("current"), -1)
    current = _parsed_at(parsed, index)
    if current is not None and not current.kind.has_document:
        # A bookmark can't be shown; a hand-edited index degrades.
        current = None
    # Tolerate a missing/garbage filter: unknown ids are harmless (they just name
    # presets this build may not have) and a non-list degrades to no filter.
    raw_hidden = data.get("hidden_pixel_presets")
    hidden = (
        # Through the alias table, so a preset hidden before a rename stays
        # hidden after it and is re-saved under the id it now has.
        {current_id(item) for item in raw_hidden if isinstance(item, str)}
        if isinstance(raw_hidden, list)
        else set()
    )
    return LoadedProject(
        # The migrated document's version, so a walked-forward file reads as
        # current; a file from the future kept the version it claimed, which is
        # what the UI warns on.
        version=_int(data.get("version"), 1),
        entries=[entry for entry in parsed if entry is not None],
        current=current,
        migrated_from=migrated_from,
        bases_count_elements=migrated_from is not None and migrated_from < 7,
        hidden_pixel_presets=hidden,
        # None for a missing or malformed ratio, which is the same state a
        # project that has never been asked is in: the hint gets to answer.
        pixel_aspect=parse_aspect(data.get("pixel_aspect")),
        folders=folders,
        skipped=skipped,
    )


_SECTIONS_BY_NAME = {kind.value: kind for kind in ContentKind}


def _folders_from(raw: object, parsed: list[Entry | None]) -> list[Folder]:
    """The ``folders`` records as folders, their members' ``folder`` set.

    Tolerant the way :func:`_bind_slice_parents` is, record by record: one whose
    name is not text, whose section is unknown, whose anchor names no row that
    can hold children, that names both scopes or neither, or whose parent is
    missing, dropped, of another scope or part of a loop, is **dropped** — and a
    record that names a dropped one as its parent goes with it. Its members are
    simply left in no folder. A member index naming nothing is skipped on its
    own; a membership that does not fit its row is kept, and shows the row at
    the root of its group (:meth:`~celpix.project.workspace.Workspace.folder_of`).
    """
    if not isinstance(raw, list):
        return []
    built: list[Folder | None] = []
    parents: list[int | None] = []
    for record in raw:
        folder = None
        parent = None
        if isinstance(record, dict) and isinstance(record.get("name"), str):
            section = _SECTIONS_BY_NAME.get(record.get("section"))
            at = _int(record.get("anchor"), None) if "anchor" in record else None
            anchor = _parsed_at(parsed, at)
            if anchor is not None and anchor.kind not in ANCHOR_KINDS:
                anchor = None
            named = ("section" in record) + ("anchor" in record)
            if named == 1 and (section is not None or anchor is not None):
                folder = Folder(record["name"], section=section, anchor=anchor)
                parent = _int(record.get("parent"), -1) if "parent" in record else None
        built.append(folder)
        parents.append(parent)
    # Parents bound until nothing changes: dropping one record can orphan the
    # records nested in it, which are then dropped in turn.
    changed = True
    while changed:
        changed = False
        for i, folder in enumerate(built):
            at = parents[i]
            if folder is None or at is None:
                continue
            parent = built[at] if 0 <= at < len(built) and at != i else None
            if parent is None or folder_scope(parent) is not folder_scope(folder):
                built[i] = None
                changed = True
            else:
                folder.parent = parent
    # A loop has every member pointing at a live record, so only a walk sees it:
    # a chain that repeats before it reaches the root is a loop, or hangs off one.
    alive: set[int] = set()
    for folder in built:
        seen: set[int] = set()
        node = folder
        while node is not None and id(node) not in seen:
            seen.add(id(node))
            node = node.parent
        if folder is not None and node is None:
            alive.add(id(folder))
    kept = [f for f in built if f is not None and id(f) in alive]
    for record, folder in zip(raw, built, strict=True):
        if folder is None or id(folder) not in alive:
            continue
        members = record.get("entries")
        for item in members if isinstance(members, list) else ():
            entry = _parsed_at(parsed, _int(item, None))
            if entry is not None:
                entry.folder = folder
    return kept


def _entry_from_dict(raw: object, base_dir: str) -> Entry:
    """One record as an entry. Raises on one that cannot be read, in words the
    person whose file it is can act on: they are shown (:class:`SkippedEntry`)."""
    if not isinstance(raw, dict):
        raise ValueError("the record is not an object")
    name = raw.get("name")
    # Anything unrecognised (hand-edited, or a kind a newer build wrote) reads
    # as a plain file rather than failing the entry.
    kind = _KINDS_BY_NAME.get(raw.get("kind"), EntryKind.FILE)
    if kind is EntryKind.COMPOSITE:
        # Alone among the kinds in having no path — it comes from no file — which
        # is why it is answered before the path check below rather than inside
        # it. Its pieces arrive empty and are filled in by
        # :func:`_bind_composite_pieces` once every entry they name is parsed.
        return Entry(
            name=name if isinstance(name, str) and name else "composite",
            kind=kind,
            path="",
            palette_row_base=_int(raw.get("palette_row_base"), None),
            **_font_from(raw),
            session=_session_from(raw.get("session")),
            pending_view=_view_from(raw.get("view")),
            pending_palette=_palette_from(raw.get("palette"), base_dir),
        )
    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError("it has no usable path")
    path = _resolve_path(path, base_dir)
    if kind is EntryKind.PALETTE:
        session = raw.get("session")
        # A palette entry is a reference plus how to read it — the container
        # that says which of its bytes are colour, and the codec that decodes
        # them — and, since it opens as a sheet of swatches, the session and
        # view of that sheet. No palette source of its own: its palette is its
        # own bytes, decoded on load (``docs/design/palette-editing.md`` §2).
        entry = Entry(
            name=name if isinstance(name, str) and name else basename(path),
            kind=kind,
            path=path,
            container_id=_plugin_id(raw.get("container_id"), RAW_CONTAINER),
            reshape_id=_plugin_id(raw.get("reshape_id"), NO_RESHAPE),
            palette_preset_id=_plugin_id(
                raw.get("palette_preset_id"), DEFAULT_PALETTE_PRESET
            ),
            # A palette never opened as a sheet stores no session, and must come
            # back without one: :func:`_session_from` builds a default graphics
            # session from nothing, and a session on a palette is what tells
            # ``composite_preset_id`` it has been opened as swatches — and what a
            # re-save would write back onto every registered palette.
            session=(_session_from(session) if isinstance(session, dict) else None),
            pending_view=_view_from(raw.get("view")),
            # Read as on every other kind, because the writer writes them on every
            # kind: the swatch sheet is a pixel document, so a font checkbox or a
            # pinned row base set on it — or kept through a change of content
            # from a font file — is the entry's to keep.
            palette_row_base=_int(raw.get("palette_row_base"), None),
            **_font_from(raw),
        )
        # Sliced and previewed like a file, so it holds preview bindings like
        # one (:func:`~celpix.project.inputs.prune_bindings`).
        _read_inputs_onto(entry, raw)
        return entry
    offset_key = "offset" if kind is EntryKind.BOOKMARK else "slice_offset"
    # A child cut from a registered palette says so; absent — every child in
    # every project written before palettes could be sliced — means a file. A
    # slice cut from a slice says so too, and its parent entry is found once
    # every entry exists (:func:`_bind_slice_parents`). A bookmark is only ever
    # anchored to a whole file, so "slice" on one means nothing and reads as one.
    parent_kind = _KINDS_BY_NAME.get(raw.get("parent"), EntryKind.FILE)
    allowed = (EntryKind.FILE, EntryKind.PALETTE)
    if kind is EntryKind.SLICE:
        allowed = (*allowed, EntryKind.SLICE)
    if parent_kind not in allowed:
        parent_kind = EntryKind.FILE
    entry = Entry(
        name=name if isinstance(name, str) and name else basename(path),
        kind=kind,
        path=path,
        extra_paths=tuple(
            _resolve_path(p, base_dir)
            for p in raw.get("extra_paths", ())
            if isinstance(p, str) and p
        ),
        slice_offset=_int(raw.get(offset_key), 0),
        slice_length=_int(raw.get("slice_length"), None),
        compression_id=_plugin_id(raw.get("compression_id"), NO_COMPRESSION),
        reshape_id=_plugin_id(raw.get("reshape_id"), NO_RESHAPE),
        parent_kind=parent_kind,
        # Absent on every slice that never overrode it, and on every project
        # written before the choice existed — SlotFill.parse gives those the
        # default, which is what they get in the dialog too.
        slot_fill=SlotFill.parse(raw.get("slot_fill")),
        # Only a literal ``true`` turns it on: a stray value must not take a
        # slice's length out of the user's hands.
        match_parent=kind is EntryKind.SLICE and raw.get("match_parent") is True,
        # Absent for every file nothing claimed — plain bytes, which is also what
        # an entry naming a container the registry no longer has falls back to.
        container_id=_plugin_id(raw.get("container_id"), RAW_CONTAINER),
        # Absent on every project written before tilemaps existed, and on every
        # ordinary pixel entry since — ContentKind.parse falls back to PIXELS,
        # which is what those entries are.
        content_kind=ContentKind.parse(raw.get("content_kind")),
        tilemap_preset_id=(_plugin_id(raw.get("tilemap_preset_id"), "") or None),
        # Absent means "whatever the format says", which is every entry that never
        # overrode it — so the default has to stay None and not 0.
        palette_row_base=_int(raw.get("palette_row_base"), None),
        **_font_from(raw),
        sprite_size_pair=_size_pair(raw.get("sprite_size_pair")),
        session=_session_from(raw.get("session")),
        pending_view=_view_from(raw.get("view")),
        pending_palette=_palette_from(raw.get("palette"), base_dir),
    )
    _read_inputs_onto(entry, raw)
    return entry


def _read_inputs_onto(entry: Entry, raw: dict) -> None:
    """Parse ``raw``'s bindings onto ``entry``, leaving the entry-shaped ones
    for :func:`_bind_inputs` to point at their targets once every entry
    exists — the same two-step every cross-entry reference here takes."""
    bindings, named = _inputs_from(raw)
    entry.inputs = bindings
    entry._pending_input_sources = tuple(named)


def _font_from(raw: dict) -> dict[str, object]:
    """The font-alphabet fields of one entry, as ``Entry`` keyword arguments.

    Tolerant throughout, the rule every reader here follows: a ``chars`` that is
    not a string reads as no run, and a malformed record in ``codes`` is skipped
    by :func:`~celpix.core.font.glyphs_from_spec` rather than costing the user
    the rest of their table.

    **The legacy read.** Before the alphabet was the entry's own data it was a
    preset the entry named, and the two shipped presets held runs this build
    still has (:data:`~celpix.core.font.TEMPLATES`). A project naming one of them
    opens with its text still readable; a project naming any other is left with
    an empty run, which is the ordinary "no alphabet yet" state and reads as hex.
    Kept rather than migrated: it is a tolerance on read that costs nothing, and
    a project re-saved here no longer names a preset at all.
    """
    font = raw.get("font")
    if not isinstance(font, dict):
        legacy = _plugin_id(raw.get("alphabet_preset_id"), "")
        base = _int(raw.get("alphabet_base"), 0) or 0
        chars = _LEGACY_PRESET_RUNS.get(legacy, ("", 0))
        return {
            "use_as_font": bool(legacy),
            "font_base": base or chars[1],
            "font_chars": chars[0],
        }
    spec = font.get("codes")
    return {
        "use_as_font": bool(font.get("use")),
        "font_base": _int(font.get("base"), 0) or 0,
        # Row counts, so negatives are meaningless rather than a direction — a
        # file carrying one is read as none, the same tolerance every field here
        # is read with.
        "font_prepend": max(0, _int(font.get("prepend"), 0) or 0),
        "font_append": max(0, _int(font.get("append"), 0) or 0),
        "font_chars": _str(font.get("chars"), ""),
        "font_codes": tuple(glyphs_from_spec(spec) if isinstance(spec, list) else ()),
    }


def _size_pair(raw: object) -> tuple[int, int] | None:
    """A stored ``[small, large]`` of tile multiples, or None for the format's own.

    Anything malformed reads as None rather than failing the entry, on the same
    tolerance the rest of the schema follows: the format's answer is a working
    fallback, and a positive pair is the only thing that means anything.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    try:
        small, large = int(raw[0]), int(raw[1])
    except (TypeError, ValueError):
        return None
    return (small, large) if small > 0 and large > 0 else None


def _session_from(raw: object) -> EntrySession:
    # The session's selection fields stay at their defaults: a project doesn't
    # store a selection, and one written by an earlier version is read past like
    # any other key this version doesn't use — an entry opens with nothing
    # selected either way. A hand-authored project may omit the preset ids
    # entirely; they fall back to the formats a fresh window starts on, so a
    # minimal project still renders.
    data = raw if isinstance(raw, dict) else {}
    return EntrySession(
        pixel_preset_id=_plugin_id(data.get("pixel_preset_id"), DEFAULT_PIXEL_PRESET),
        palette_preset_id=_plugin_id(
            data.get("palette_preset_id"), DEFAULT_PALETTE_PRESET
        ),
        palette_mode=PaletteMode.parse(data.get("palette_mode")),
        preview_compression_id=_plugin_id(data.get("compression_id"), NO_COMPRESSION),
        palette_view_preset_id=_plugin_id(
            data.get("palette_view_preset_id"), DEFAULT_PALETTE_PRESET
        ),
    )


def _view_from(raw: object) -> ViewOptions | None:
    if not isinstance(raw, dict):
        return None
    defaults = ViewOptions()
    return ViewOptions(
        columns=_int(raw.get("columns"), defaults.columns),
        rows=_int(raw.get("rows"), defaults.rows),
        palette_row=_int(raw.get("palette_row"), defaults.palette_row),
        tile_offset=_int(raw.get("offset"), defaults.tile_offset),
        byte_nudge=_int(raw.get("byte_nudge"), defaults.byte_nudge),
        block_columns=_int(raw.get("block_columns"), defaults.block_columns),
        block_rows=_int(raw.get("block_rows"), defaults.block_rows),
        block_order=_block_order(raw),
        two_dimensional=bool(raw.get("two_dimensional", defaults.two_dimensional)),
        bitmap_width=_int(raw.get("bitmap_width"), defaults.bitmap_width),
        # Absent on every entry that is not a paged tilemap. A value the file no
        # longer has pages for is not checked here — the document does that when it
        # resolves the assembly, which is where the page count is known
        # (:attr:`~celpix.core.document.Document.pages_across`).
        pages_across=_int(raw.get("pages_across"), defaults.pages_across),
        show_all_frames=bool(raw.get("show_all_frames", defaults.show_all_frames)),
        frame=_frame_layout(raw),
        show_origin=bool(raw.get("show_origin", defaults.show_origin)),
        transparent_zero=bool(raw.get("transparent_zero", defaults.transparent_zero)),
        tile_rearrangement=_tile_rearrangement(raw),
        show_rearranged=bool(raw.get("show_rearranged", defaults.show_rearranged)),
        palette_regions=_palette_regions(raw),
    )


def _frame_layout(raw: dict) -> FrameLayout:
    """A sprite map's frame box, on the tolerance rule: a size outside the
    spin's range is clamped into it and an alignment the bar does not offer
    reads as ``fit`` — the default reading, never a refused open."""

    def align(key: str, choices: tuple[str, ...]) -> str:
        value = raw.get(key)
        return value if isinstance(value, str) and value in choices else "fit"

    def size(key: str) -> int:
        return max(0, min(FRAME_SIZE_MAX, _int(raw.get(key), 0) or 0))

    return FrameLayout(
        width=size("frame_width"),
        height=size("frame_height"),
        align_x=align("frame_align_x", FRAME_ALIGN_X),
        align_y=align("frame_align_y", FRAME_ALIGN_Y),
    )


def _tile_source_dict(
    source: TileSource, positions: dict[int, int]
) -> dict[str, object]:
    """A bound tile source as JSON. ``base_index`` and ``addressing`` ride along
    when they are set.

    A binding holds the bound :class:`Entry` itself, and a file cannot name an
    object — so this is where it becomes a **position**, and
    :func:`_bind_tile_sources` is where a position becomes an object again. The
    two are the only places the positional form exists, which is what keeps it
    from being something the running editor can get wrong: in a file the list is
    fixed, so "the third entry" names something, and in a session it does not
    (:class:`~celpix.project.workspace.TileSource`).

    ``-1`` for an entry that is not in the list, which is what a binding onto a
    closed entry writes: it round-trips to unbound rather than to whatever now
    sits at the index a stale number would have held.

    No path: the tiles are always another entry in this same project, and that
    entry stores its own path once, where relocating it fixes both.
    """
    at = positions.get(id(source.entry), -1)
    data: dict[str, object] = {"mode": source.mode.value, "entry_index": at}
    if source.base_index:
        data["base_index"] = source.base_index
    # Only an override: unset is the format's own reading, and a project that
    # never chose one stays byte-identical to one written before the key.
    if source.addressing is not None:
        data["addressing"] = source.addressing.value
    return data


def _tile_source(raw: dict) -> tuple[TileSource, int] | None:
    """A stored tile source and the entry position it named, or ``None``.

    The position is handed back separately because the entry it names may not be
    parsed yet — :func:`_bind_tile_sources` resolves it once they all are.

    Tolerant like the rest of this path: an unreadable binding leaves the tilemap
    unbound — it opens showing placeholder cells and can be re-pointed — rather
    than failing the entry and losing the map as well as its tiles.
    """
    data = raw.get("tile_source")
    if not isinstance(data, dict):
        return None
    try:
        mode = TileMode(data.get("mode"))
    except ValueError:
        return None
    if mode is TileMode.NONE:
        return None
    try:
        addressing = IndexAddressing(data["addressing"])
    except (KeyError, ValueError, TypeError):
        # Unset, or a word this build does not know: the format's own reading,
        # which is what a binding that states nothing means.
        addressing = None
    source = TileSource(
        mode=mode,
        base_index=_int(data.get("base_index"), 0) or 0,
        addressing=addressing,
    )
    return source, _int(data.get("entry_index"), -1)


def _parsed_at(parsed: list[Entry | None], at: int | None) -> Entry | None:
    """The entry a stored position names, or None when it names none — a
    hand-edited index out of range, or a dropped entry's slot."""
    return parsed[at] if at is not None and 0 <= at < len(parsed) else None


def _bind_slice_parents(raw_entries: list, parsed: list[Entry | None]) -> None:
    """Point every nested slice at the parent slice its stored position named.

    Resolved against ``parsed`` **including the entries that failed to parse**,
    for the reason :func:`_bind_tile_sources` gives.

    A position that names nothing, names something other than a slice, names the
    entry itself, or closes a loop leaves the entry nested with **no** parent —
    a broken chain, which opens inert and says so
    (:meth:`~celpix.project.workspace.Workspace.chain_broken`). Never read as a
    slice of the file instead: its offset counts in a parent's decoded bytes, and
    at that offset in the file are bytes it never named.
    """
    for raw, entry in zip(raw_entries, parsed, strict=True):
        if entry is None or entry.parent_kind is not EntryKind.SLICE:
            continue
        at = _int(raw.get("parent_index"), -1) if isinstance(raw, dict) else -1
        target = _parsed_at(parsed, at)
        if target is None or target is entry or target.kind is not EntryKind.SLICE:
            continue
        entry.parent_entry = target
    # A loop can only be seen once every link is in place: each entry of one
    # points at a real slice, just never at a file. Every member is cut loose,
    # found first and cleared after, so which of them was listed first does not
    # decide which one keeps a parent.
    looped = []
    for entry in parsed:
        if entry is None or entry.parent_entry is None:
            continue
        seen: set[int] = set()
        node = entry.parent_entry
        while node is not None and node is not entry and id(node) not in seen:
            seen.add(id(node))
            node = node.parent_entry
        if node is entry:
            looped.append(entry)
    for entry in looped:
        entry.parent_entry = None


def _bind_tile_sources(raw_entries: list, parsed: list[Entry | None]) -> None:
    """Point every parsed binding at the entry its stored position named.

    Resolved against ``parsed``, which is **positional including the entries that
    failed to parse** — a stored index counts those, since it was written against
    a list that had them. Resolving against the surviving entries instead would
    shift every binding past a dropped one onto its neighbour.

    A position naming nothing leaves the map unbound, on the same rule the rest
    of this module follows: the map opens on placeholders and can be re-pointed.
    """
    for raw, entry in zip(raw_entries, parsed, strict=True):
        if entry is None or not isinstance(raw, dict):
            continue
        found = _tile_source(raw)
        if found is None:
            continue
        source, at = found
        target = _parsed_at(parsed, at)
        entry.tile_source = replace(source, entry=target) if target else None


def _inputs_dict(
    entry: Entry, positions: dict[int, int], registry: Registry | None
) -> dict[str, object]:
    """An entry's input bindings as JSON: ``plugin id -> key -> binding``.

    Keyed by the **plugin**, so two codecs that both call an input ``table`` can
    never be handed each other's bytes, and so that a picker moved away and back
    finds its bindings where it left them. Which keys appear on a binding says
    which shape it is (``docs/design/plugin-inputs.md`` §3):

    - a **region** writes ``offset`` and ``length``;
    - an integer **read from bytes** writes ``offset``, ``width`` and ``endian``;
    - a **literal** integer is a bare number;
    - a **flag** is a bare ``true`` or ``false``;
    - a **choice** is its option's key, a bare string.

    Either of the first two adds ``entry_index`` when it reaches into another
    entry — the position rule :func:`_tile_source_dict` states, ``-1`` for one
    that is no longer in the list, which round-trips to unbound. Without it the
    range is into the entry's own file, absolute from byte 0.

    Pruned against ``registry`` when there is one, and sorted at both levels so
    the file is stable under a diff.
    """
    bindings = prune_bindings(entry, registry) if registry is not None else entry.inputs
    out: dict[str, object] = {}
    for plugin_id in sorted(bindings):
        written: dict[str, object] = {}
        for key in sorted(bindings[plugin_id]):
            written[key] = _binding_dict(bindings[plugin_id][key], positions)
        if written:
            out[plugin_id] = written
    return out


def _binding_dict(binding: InputBinding, positions: dict[int, int]) -> object:
    if isinstance(binding, bool | str):
        return binding
    if isinstance(binding, RegionBinding):
        data: dict[str, object] = {"offset": binding.offset, "length": binding.length}
    elif isinstance(binding, IntegerFromBytes):
        data = {
            "offset": binding.offset,
            "width": binding.width,
            "endian": "little" if binding.little_endian else "big",
        }
    else:
        return int(binding)
    if binding.entry is not None:
        data["entry_index"] = positions.get(id(binding.entry), -1)
    return data


def _inputs_from(raw: dict) -> tuple[dict[str, Bindings], list[tuple[str, str, int]]]:
    """Stored bindings, and the entry position each entry-shaped one named.

    The positions come back separately for the reason :func:`_pieces_from`'s do
    — the entries they name may not be parsed yet — and :func:`_bind_inputs`
    resolves them once they all are. Until then such a binding holds ``None``
    for its entry, which reads as "this file"; the binder replaces it or drops
    it, never leaves it.

    Tolerant like the rest of this path: a malformed binding is skipped rather
    than failing the entry, and a plugin whose bindings are all malformed writes
    no key. Which shape a binding is comes from which keys it has, so a binding
    from a newer build with keys this one does not know reads as nothing.
    """
    data = raw.get("inputs")
    if not isinstance(data, dict):
        return {}, []
    bindings: dict[str, Bindings] = {}
    named: list[tuple[str, str, int]] = []
    for plugin_id, items in data.items():
        if not isinstance(plugin_id, str) or not isinstance(items, dict):
            continue
        # Through the alias table, like every other plugin id in the file: a
        # renamed codec must find its bindings under its new name. The pending
        # entry references carry the same id, or the binder looks under the old
        # one, misses, and leaves an entry-shaped binding reading "this file".
        canonical = current_id(plugin_id)
        parsed: Bindings = {}
        for key, item in items.items():
            if not isinstance(key, str):
                continue
            binding = _binding_from(item)
            if binding is None:
                continue
            parsed[key] = binding
            if isinstance(item, dict) and "entry_index" in item:
                named.append((canonical, key, _int(item.get("entry_index"), -1)))
        if parsed:
            # Merged, not replaced: an old id and its successor both present
            # (a hand-merged file) land on one plugin.
            bindings.setdefault(canonical, {}).update(parsed)
    return bindings, named


def _binding_from(item: object) -> InputBinding | None:
    # A string is kept whatever it says: whether it is one of the plugin's
    # choices is the resolver's question, which refuses it with a notice
    # rather than letting it vanish here and read as the default.
    if isinstance(item, bool | int | str):
        return item
    if not isinstance(item, dict):
        return None
    offset = _int(item.get("offset"), None)
    if offset is None or offset < 0:
        return None
    if "width" in item:
        width = _int(item.get("width"), None)
        if width is None or width <= 0:
            return None
        return IntegerFromBytes(
            offset=offset, width=width, little_endian=item.get("endian") == "little"
        )
    length = _int(item.get("length"), None)
    if length is None or length < 0:
        return None
    return RegionBinding(offset=offset, length=length)


def _bind_inputs(raw_entries: list, parsed: list[Entry | None]) -> None:
    """Point every entry-shaped binding at the entry its position named.

    Resolved against ``parsed`` including the entries that failed to parse, for
    the reason :func:`_bind_tile_sources` gives. A position naming nothing
    **drops the binding**: left as it was it would read as "this file" and
    silently decode against the wrong bytes, where an unbound input opens the
    entry degraded with a notice naming what to bind.
    """
    for raw, entry in zip(raw_entries, parsed, strict=True):
        if entry is None or not isinstance(raw, dict):
            continue
        for plugin_id, key, at in entry._pending_input_sources:
            target = _parsed_at(parsed, at)
            bindings = entry.inputs.get(plugin_id)
            if bindings is None or key not in bindings:
                continue
            if target is None:
                del bindings[key]
                if not bindings:
                    del entry.inputs[plugin_id]
            else:
                bindings[key] = replace(bindings[key], entry=target)
        entry._pending_input_sources = ()


def _pieces_list(entry: Entry, positions: dict[int, int]) -> list[dict[str, object]]:
    """A composite's pieces as JSON, in order — positions, like a tile source.

    A piece holds the source :class:`Entry` itself and a file cannot name an
    object, so this is where it becomes a **position** and
    :func:`_bind_composite_pieces` is where it becomes an object again. The same
    two-places rule :func:`_tile_source_dict` states, for the same reason.

    Every length here is **bytes**, into the source's resolved data — its
    decompressed stream where it is compressed, its own bytes where it is not
    (:class:`~celpix.project.workspace.CompositePiece`). Which keys appear says
    which shape the piece is:

    - A **pad** writes ``length`` and no ``entry_index``: it names nothing, and
      its length is the whole of it. A pad that runs **up to a position** writes
      ``until`` instead — the byte of the composite it ends at — and no
      ``length``, since its length depends on the runs before it; ``measured``
      beside it where nonzero, as a source writes it.
    - A **whole-entry** source writes ``entry_index`` and ``measured`` — how many
      bytes the run last resolved to, which is what lets a composite keep its
      shape when that piece cannot be read on the next open.
    - A **ranged** source writes ``length`` (and ``offset`` where it is not 0) as
      well, because those are the user's request rather than an observation, and
      a request has to survive a load that cannot read the source
      (``docs/design/composite-entry.md``).
    - A source with an ``offset`` and **no** ``length`` runs from that offset to
      the end of the source, rounded up to a whole tile like a whole-entry run —
      ranged by its start alone, so it is not a whole-entry piece.

    ``-1`` for a source that is no longer in the list, which round-trips to a pad
    of the right length rather than to whatever now sits at a stale index.
    """
    out: list[dict[str, object]] = []
    for piece in entry.pieces:
        data: dict[str, object] = {}
        if piece.pads_until:
            data["until"] = piece.until
            if piece.measured:
                data["measured"] = piece.measured
            out.append(data)
            continue
        if piece.is_pad:
            data["length"] = piece.extent
            out.append(data)
            continue
        data["entry_index"] = positions.get(id(piece.entry), -1)
        if piece.offset:
            data["offset"] = piece.offset
        if piece.length:
            data["length"] = piece.length
        # Omitted when it says nothing a reload would not measure again anyway,
        # so an unopened composite's pieces stay as small as their request.
        if piece.measured:
            data["measured"] = piece.measured
        out.append(data)
    return out


def _pieces_from(raw: dict) -> list[tuple[CompositePiece, int]]:
    """Stored pieces and the entry position each named, in order.

    The positions come back separately because the entries they name may not be
    parsed yet — :func:`_bind_composite_pieces` resolves them once they all are.
    A piece with no ``entry_index`` is a pad and gets ``-1``, which resolves to
    the same thing a missing source does: blank tiles, at the length recorded.

    Tolerant like the rest of this path — a malformed piece becomes a pad rather
    than failing the entry, so a composite opens with a hole in it and can be
    repaired in the dialog instead of being lost.
    """
    items = raw.get("pieces")
    if not isinstance(items, list):
        return []
    out: list[tuple[CompositePiece, int]] = []
    for item in items:
        if not isinstance(item, dict):
            out.append((CompositePiece(), -1))
            continue
        # ``length`` on a source *is* a range — the writer omits it for a whole
        # entry — so a file that carries one pins that run to those bytes.
        length = max(0, _int(item.get("length"), 0) or 0)
        offset = max(0, _int(item.get("offset"), 0) or 0)
        measured = max(0, _int(item.get("measured"), 0) or 0)
        at = _int(item.get("entry_index"), -1)
        # A position to pad up to belongs to a pad alone. A source that carries
        # one ignores it, and so does a source that fails to resolve — it
        # becomes a pad of its recorded size, not one up to a stale position.
        until = 0 if "entry_index" in item else max(0, _int(item.get("until"), 0) or 0)
        out.append(
            (
                CompositePiece(
                    offset=offset, length=length, measured=measured, until=until
                ),
                at,
            )
        )
    return out


def _bind_composite_pieces(raw_entries: list, parsed: list[Entry | None]) -> None:
    """Point every parsed composite piece at the entry its position named.

    Resolved against ``parsed`` **including the entries that failed to parse**,
    for the reason :func:`_bind_tile_sources` gives: a stored index counts those,
    so resolving against the survivors would shift every piece past a dropped one
    onto its neighbour — and in a composite that is not a wrong binding but a
    wrong *picture*, since the runs are laid end to end.

    A position naming nothing, or naming something a composite may not read
    (:func:`~celpix.project.workspace.can_compose` — another composite, a map, a
    palette), leaves a pad of the recorded length. So a composite whose source
    has gone keeps its shape and every map indexing it still lands on the right
    tiles; the run is simply blank, and the load says so.
    """
    for raw, entry in zip(raw_entries, parsed, strict=True):
        if entry is None or entry.kind is not EntryKind.COMPOSITE:
            continue
        if not isinstance(raw, dict):
            continue
        pieces = []
        for piece, at in _pieces_from(raw):
            target = _parsed_at(parsed, at)
            usable = target is not None and can_compose(entry, target)
            pieces.append(replace(piece, entry=target if usable else None))
        entry.pieces = tuple(pieces)


def _bind_palette_entries(raw_entries: list, parsed: list[Entry | None]) -> None:
    """Point every entry-shaped palette source at the entry its position named.

    Resolved against ``parsed`` **including the entries that failed to parse**,
    for the reason :func:`_bind_tile_sources` gives: a stored index counts those,
    so resolving against the survivors would shift every reference past a dropped
    one onto its neighbour.

    Forward references are ordinary here — a graphic routinely sits before the
    composite assembling its colours — which is why this runs as a second pass
    rather than inside :func:`_entry_from_dict`. A position naming nothing, or
    naming something that cannot supply a palette
    (:func:`~celpix.project.workspace.can_supply_palette` — a map, a bookmark,
    the entry itself, or any source when the entry is a palette file), leaves the
    source naming nothing and the entry opens on the default palette with the
    load's usual notice.

    ``palette_entry`` is set alongside the pending source, so the reverse lookup
    answers for an entry nobody has activated yet.
    """
    for raw, entry in zip(raw_entries, parsed, strict=True):
        if entry is None or not isinstance(raw, dict):
            continue
        source = entry.pending_palette
        if source is None or entry.session is None:
            continue
        if entry.session.palette_mode is not PaletteMode.ENTRY:
            continue
        palette = raw.get("palette")
        at = _int(palette.get("entry"), -1) if isinstance(palette, dict) else -1
        target = _parsed_at(parsed, at)
        if target is None or not can_supply_palette(entry, target):
            continue
        source.entry = target
        entry.palette_entry = target


def _palette_regions(raw: dict) -> PaletteRegions:
    """Stored pinned regions, skipping any triple that isn't three ints.

    Tolerant like everything else on this path: a malformed span is dropped and
    the rest of the entry opens. ``from_regions`` normalizes whatever survives, so
    a hand-edited file with overlapping or unsorted spans still loads to a
    well-formed set rather than one the lookup can't trust.
    """
    items = raw.get("palette_regions")
    if not isinstance(items, list):
        return PaletteRegions()
    parsed = []
    for item in items:
        if not isinstance(item, list | tuple) or len(item) != 3:
            continue
        try:
            start, length, row = (int(v) for v in item)
        except (TypeError, ValueError):
            continue
        if length > 0 and start >= 0 and row >= 0:
            parsed.append(PaletteRegion(start, length, row))
    return PaletteRegions.from_regions(parsed)


def _tile_rearrangement(raw: dict) -> TileRearrangement:
    """A stored rearrangement, or the identity map for anything unusable.

    Hand-edited or truncated pairs can describe something that isn't a
    permutation, which :class:`TileRearrangement` refuses to build. A project
    that won't open is worse than one that opens unrearranged, so a bad map is
    dropped rather than raised — the tiles are all still there, just in file
    order.

    ``tile_map`` is the key this was written under before the type was renamed.
    It is still read, because a project file outlives the name we happened to
    give the class, and a silently unrearranged reopen is exactly the kind of
    data loss the tolerance above exists to avoid.
    """
    pairs = raw.get("tile_rearrangement", raw.get("tile_map"))
    try:
        return TileRearrangement.from_pairs(
            _int_pairs(pairs), _int_pairs(raw.get("tile_orientations"))
        )
    except (ValueError, TypeError):
        return TileRearrangement()


def _int_pairs(raw: object) -> list[tuple[int, int]]:
    """The well-formed two-integer entries of a stored pair list."""
    if not isinstance(raw, list):
        return []
    return [
        (int(pair[0]), int(pair[1]))
        for pair in raw
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    ]


def _block_order(raw: dict) -> str:
    order = raw.get("block_order")
    # An absent or unrecognised order reads as the plain one: an arrangement that
    # can't be named is better opened in file order than not opened.
    return order if order in BLOCK_ORDERS else "row"


def _palette_from(raw: object, base_dir: str) -> PaletteSource | None:
    if not isinstance(raw, dict):
        return None
    colors = raw.get("colors")
    if isinstance(colors, list):
        # Not :func:`~celpix.core.palette.parse_argb`: the file's colours are the
        # 32-bit values themselves, read at any digit count, where that one reads
        # what a person typed and so takes six digits as opaque.
        try:
            parsed = [int(str(color).lstrip("#"), 16) & 0xFFFFFFFF for color in colors]
        except ValueError:
            return None  # unparseable colors: fall back to the default palette
        return PaletteSource(colors=parsed)
    path = raw.get("path")
    if isinstance(path, str) and path:
        return PaletteSource(
            path=_resolve_path(path, base_dir), offset=_int(raw.get("offset"), 0)
        )
    if "entry" in raw:
        # The entry it names may not be parsed yet, so the object is left for
        # :func:`_bind_palette_entries` once every entry exists. Until then this
        # is an entry-shaped source naming nothing, which the restore degrades
        # to the default palette exactly as an unresolvable one does.
        return PaletteSource(offset=_int(raw.get("offset"), 0), entry=None)
    if "offset" in raw:
        return PaletteSource(offset=_int(raw.get("offset"), 0))
    return None


def _int(value: object, default: int | None) -> int | None:
    # bool is an int subclass; a stray `true` must not become a count of 1.
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _str(value: object, default: str) -> str:
    return value if isinstance(value, str) and value else default


def _plugin_id(value: object, default: str) -> str:
    """A stored plugin or preset id, forwarded through any rename since.

    Applied on **load**, so the workspace only ever holds current ids and the
    next save writes them: a project touched after an upgrade stops depending on
    the alias table, while one that is never re-saved keeps opening through it
    indefinitely (:mod:`celpix.plugins.aliases`).

    An id this build has never heard of is left exactly as it was, renamed or
    not. It may belong to a plugin the user has yet to install, and rewriting it
    to a default would turn "your plugin is missing" into "your setting is gone".
    """
    return current_id(_str(value, default))


# -- path handling (docs/design/project-format.md §3) ----------------------
@lru_cache(maxsize=8192)
def _stored_form(target: str, base_dir: str) -> str:
    """:func:`_store_path`'s answer for two **absolute** paths, memoised.

    Worth a cache because :func:`project_dict` is how the window asks "does this
    project differ from the file?" — after every edit, over every entry. A project
    with hundreds of entries relativises well over a thousand paths per question,
    and ``relpath`` (which abspaths both arguments again on the way in) is the
    expensive part of it.

    Sound to memoise only because both arguments are absolute: the answer is then
    pure string arithmetic, with no dependence on the working directory the key
    does not carry, and none on the filesystem — so a file appearing, moving or
    vanishing cannot stale an entry here.
    """
    try:
        stored = relpath(target, base_dir)
    except ValueError:  # e.g. another drive letter on Windows — keep absolute
        stored = target
    return stored.replace(sep, "/")


def _store_path(target: str, base_dir: str | None) -> str:
    """``target`` as stored in the project: relative to the project file with
    POSIX separators when on the same drive/tree, absolute otherwise.

    ``base_dir`` is ``None`` for the **clipboard** form of an entry
    (:func:`entries_payload`), which has no file to be relative to: a copy has to
    survive being pasted into a project saved somewhere else entirely, and only
    an absolute path means the same thing in both.
    """
    if base_dir is None:
        return abspath(target).replace(sep, "/")
    if isabs(target) and isabs(base_dir):
        return _stored_form(target, base_dir)
    # A relative path means whatever the working directory says, so it is resolved
    # here rather than under the cache key.
    return _stored_form(abspath(target), abspath(base_dir))


def _resolve_path(stored: str, base_dir: str) -> str:
    """A stored path back to a usable one, tolerating case differences.

    The same checkout is used from Windows and WSL, so a path written on a
    case-insensitive filesystem must still find its file on a case-sensitive
    one. A path that resolves nowhere is returned as-is — the entry stays
    listed and fails (with that path in the message) at activation.
    """
    path = stored if isabs(stored) else join(base_dir, stored)
    path = normpath(path)
    # Through the workspace's helper, so a load opened inside
    # :func:`~celpix.project.workspace.one_disk_scan` shares its answer with the
    # readers that ask the same question again the moment the entries land - the
    # Files list drawing its warnings, and Locate arming itself.
    return path if path_exists(path) else _match_case(path)


def _match_case(path: str) -> str:
    # Walk up to the deepest existing ancestor, then re-descend matching each
    # missing segment case-insensitively against the real directory listing.
    head, missing = path, []
    while not exists(head):
        head, tail = split(head)
        if not tail:  # hit the root without finding an existing ancestor
            return path
        missing.append(tail)
    for segment in reversed(missing):
        candidate = join(head, segment)
        if not exists(candidate):
            try:
                names = listdir(head)
            except OSError:
                return path
            fold = segment.casefold()
            match = next((n for n in names if n.casefold() == fold), None)
            if match is None:
                return path  # genuinely missing — keep the literal path
            candidate = join(head, match)
        head = candidate
    return head
