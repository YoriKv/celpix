"""Cut, copy, paste and duplicate over the *rows* of the files pane.

What travels is an **entry** — a reference to a file plus the settings that file
is read through — and never the bytes behind it. Copying a slice puts its
offsets, codec and session on the clipboard; pasting it gives the project a
second way in to a region that is still written exactly once, and cutting a row
takes the way in away without touching anything on disk. This is the list
equivalent of :mod:`~celpix.ui.main_window.clipboard_ops`, which does the same
four verbs over tiles.

The payload is the **project form** of an entry, absolute-pathed
(:func:`~celpix.project.projectfile.entries_payload`). One writer for the file
and the clipboard means a paste can never carry less than a save does, and it is
what lets a copy cross between two celPix windows — and outlive either of them.

Two rules shape everything below.

**A file is its path.** ``find_file`` returns the entry for a path rather than
one of several, and a slice finds its parent by path, so a second row over one
file would be a second document over one buffer: two sets of unsaved edits, and
a write that silently drops one of them. So a file or a palette can be copied
freely and pasted *anywhere it is not already open*, and duplicating one in place
is refused. A slice and a bookmark carry no such identity — ``Entry`` is
``eq=False`` precisely because two of them may share coordinates — so those are
the kinds Duplicate is for.

**A pasted slice keeps the depth it was copied from; the row the paste is
aimed at only picks the chain.** Pointing at a second, differently-patched copy
of a ROM and pasting a whole set of slices onto it is the operation this exists
for, and it works because offsets are kept — which means something only while
they count from the same kind of buffer. So a slice of a file lands under the
file the targeted row's chain ends at, whichever row of that chain was aimed at,
and a slice nested *n* deep lands in the chain's slice *n* deep; a chain with no
such slice refuses it, saying why, rather than read an offset into unpacked bytes
as a file offset. Falling back to the parent the copy remembers is what makes a
paste into an empty project restore what was copied. A slice nested in another is
copied with everything under it, and the links inside a copied set are kept —
they name rows of the same payload by position.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from os.path import basename, exists
from typing import TYPE_CHECKING

from celpix.project import projectfile
from celpix.project.inputs import iter_bindings, names_entry, with_bindings
from celpix.project.workspace import (
    Entry,
    EntryKind,
    Workspace,
    entry_palette_entry,
    repair_presets,
    section_kind,
)
from celpix.ui import clipboard
from celpix.ui.undo_commands import PasteEntriesCommand
from celpix.ui.widgets import counted

#: The two kinds that are a *window into* another file, and so the two a paste
#: has to find a parent for.
_CHILD_KINDS = (EntryKind.SLICE, EntryKind.BOOKMARK)

#: The two kinds a child can be a window into (:attr:`~celpix.project.workspace.
#: Entry.parent_kind`): a copied parent of either keeps its children with it.
_PARENT_KINDS = (EntryKind.FILE, EntryKind.PALETTE)

#: The kinds that may exist more than once, because their identity is not a path.
#: A superset of :data:`_CHILD_KINDS`, and the two were one list until a
#: **composite** turned out to be the second without being the first: it is
#: identified by nothing (its ``path`` is ``""``) and so may be pasted twice, but
#: it is a window into no file and has no parent to be found for it.
_MULTIPLE_KINDS = (*_CHILD_KINDS, EntryKind.COMPOSITE)

#: The slot a **tile binding** is remembered under in :meth:`~EntryClipboardMixin.
#: _live_bindings`, beside the numbered slots a composite's pieces use. Negative
#: so it can never collide with a piece index.
TILE_SLOT = -1
#: The slot an **ENTRY-mode palette**'s source is remembered under — the entry
#: whose bytes this row's colours are decoded from
#: (``docs/design/palette-editing.md``). One per row, like the tile binding.
PALETTE_SLOT = -2
#: The slot a **nested slice**'s parent slice is remembered under — the one row
#: a copied nested slice can be put back under when its parent was not copied
#: with it. One per row.
PARENT_SLOT = -3
#: Where the slots for a row's **input bindings** start, counting down: the
#: *n*-th binding that names an entry (in :func:`~celpix.project.inputs.
#: iter_bindings` order) sits at ``INPUT_SLOT_BASE - n``. Below the three above
#: so the five kinds of reference a row can hold never share a number.
INPUT_SLOT_BASE = -4


@dataclass(frozen=True)
class _Refusal:
    """A lone copied child that no row of the targeted chain can hold, with the
    sentence the status bar says it in — the third answer
    :meth:`~EntryClipboardMixin._paste_host` gives, beside a host and "aims at
    nothing"."""

    reason: str


def _named_bindings(entry: Entry):  # noqa: ANN202 — Iterator[tuple[str, str, RegionBinding | IntegerFromBytes]]
    """``entry``'s input bindings that name an entry, in the order the payload
    writes them — the order both halves of the join are counted in."""
    return (
        (plugin, key, binding)
        for plugin, key, binding in iter_bindings(entry)
        if names_entry(binding)
    )


def _rows_at(
    entries: list[Entry], path: str, kinds: tuple[EntryKind, ...]
) -> list[Entry]:
    """The rows of ``kinds`` in ``entries`` whose path is ``path``.

    :class:`~celpix.project.workspace.Workspace`'s own lookups against a list the
    workspace does not hold yet: a paste works out every position before it
    changes anything, so each placement has to be decided against what the ones
    before it already added.
    """
    key = Workspace.path_key(path)
    return [e for e in entries if e.kind in kinds and Workspace.path_key(e.path) == key]


def _subtree_end(row: Entry, pending: list[Entry]) -> int:
    """The index just past ``row`` and everything nested under it in ``pending``."""
    group = [row, *Workspace.descendants_in(row, pending)]
    return max(pending.index(e) for e in group) + 1


if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


class EntryClipboardMixin(_Host):
    """The four clipboard verbs over the files pane's rows.

    A slice of :class:`~celpix.ui.main_window.window.MainWindow`, not a
    standalone object: it reads and writes the window's workspace and its undo
    stack. See the module docstring for what it owns, and the package docstring
    for why these are mixins.
    """

    # -- copying out ----------------------------------------------------------
    def _copy_entry(self, entry: Entry) -> None:
        """Put ``entry`` on the clipboard — with everything nested under it.

        A file takes its slices and bookmarks the way a removal does, and a slice
        the slices nested in it: they are windows into it and mean nothing
        without it, so a copy that left them behind would paste a ROM and lose
        the work of finding things inside it.
        """
        copied = self._entry_group(entry)
        clipboard.put_entries(
            projectfile.entries_payload(
                copied, self._workspace.entries, clipboard.SESSION_TOKEN
            ),
            [e.path for e in copied],
            self._live_bindings(copied),
        )
        self.statusBar().showMessage(f"Copied {self._describe(copied)}.")

    def _live_bindings(self, entries: list[Entry]) -> dict[tuple[int, int], Entry]:
        """Every entry a copied row points at, under the record key it is written
        with.

        The half of a copy that has to stay an **object**. A reference to an entry
        is held by identity everywhere else in the editor for a stated reason — a
        position "silently names a different entry the moment anything ahead of it
        is closed or reordered" (:class:`~celpix.project.workspace.TileSource`) —
        and a clipboard is precisely where that happens, since a copy outlives
        every drag, close and open between it and the paste.

        The key is ``(position at copy time, slot)``. The position is what the
        record carries as ``source_index`` — not a reference to anything, just the
        join between the two halves of one payload. The **slot** distinguishes the
        several references one row can hold: ``TILE_SLOT`` for a map's binding,
        and the piece's own index for a composite, which points at one entry per
        run rather than one in total.
        """
        positions = {id(e): i for i, e in enumerate(self._workspace.entries)}
        bound: dict[tuple[int, int], Entry] = {}
        for entry in entries:
            at = positions.get(id(entry))
            if at is None:
                continue
            source = entry.tile_source
            if source is not None and source.entry is not None:
                bound[(at, TILE_SLOT)] = source.entry
            palette_source = entry_palette_entry(entry)
            if palette_source is not None:
                bound[(at, PALETTE_SLOT)] = palette_source
            for slot, piece in enumerate(entry.pieces):
                if piece.entry is not None:
                    bound[(at, slot)] = piece.entry
            if entry.parent_kind is EntryKind.SLICE and entry.parent_entry is not None:
                bound[(at, PARENT_SLOT)] = entry.parent_entry
            for n, (_plugin, _key, binding) in enumerate(_named_bindings(entry)):
                bound[(at, INPUT_SLOT_BASE - n)] = binding.entry
        return bound

    def _cut_entry(self, entry: Entry) -> None:
        """Copy ``entry`` and take it out of the list.

        No confirmation, unlike Remove — which is not an inconsistency but the
        difference between the two gestures. A cut says where the row is going,
        it is on the clipboard the moment it leaves, and the removal itself is
        one Ctrl+Z away with the entry's document and session intact. Remove says
        only "gone", which is why it asks.

        The one cut that still asks is a **palette other entries render**:
        removing it re-homes each of them onto a frozen copy of its colors, which
        is a change to those entries rather than to this row, and the prompt
        naming them is the only place that is said.
        """
        self._copy_entry(entry)
        self._remove_entry(entry, confirm=False)

    def _entry_group(self, entry: Entry) -> list[Entry]:
        """``entry`` and the rows that travel with it, parent before child."""
        return [entry, *self._workspace.descendants_of(entry)]

    @staticmethod
    def _describe(entries: list[Entry]) -> str:
        """``'"tiles.bin" and 2 slices'`` — what a status line calls a group."""
        first = f'"{entries[0].name}"'
        rest = len(entries) - 1
        return first if not rest else f"{first} and {counted(rest, 'row')}"

    # -- pasting in -----------------------------------------------------------
    def _paste_entries(self, target: Entry | None) -> None:
        """Add the clipboard's entries, aimed at ``target``'s row."""
        payload = clipboard.take_entries() or {}
        copied = projectfile.entries_from_payload(payload)
        if not copied:
            self.statusBar().showMessage("Nothing on the clipboard to paste here.")
            return
        # The remembered bindings belong to whichever copy this process took last,
        # so they are only this payload's if this process wrote it. A copy from
        # another window keys nothing here, and its maps arrive unbound.
        bindings = clipboard.take_bindings() if self._is_this_session(payload) else {}
        self._place_copies(copied, target, bindings=bindings, beside=target)

    def _duplicate_entry(self, entry: Entry) -> None:
        """A second row over the same region, without touching the clipboard.

        Only where a second row can *mean* something — a slice or a bookmark. On
        a file or a palette the answer is a message rather than a disabled key: a
        row's identity being its path is not obvious from looking at it, and
        Ctrl+D doing nothing at all would read as a bug.

        A slice is duplicated with the slices nested in it, the copies nested in
        the copy, and lands beside the original — under the same parent, which is
        the row it is aimed at, and the one row of its chain at its own depth.
        """
        if entry.kind not in _MULTIPLE_KINDS:
            what = "A file" if entry.kind is EntryKind.FILE else "A palette"
            self.statusBar().showMessage(
                f"{what} can only be open once. Duplicate one of its slices instead."
            )
            return
        # Round-tripped through the payload rather than deep-copied by hand, so a
        # duplicate is the same operation as a paste and cannot drift from it —
        # but through memory, leaving whatever is on the clipboard alone.
        group = self._entry_group(entry)
        payload = projectfile.entries_payload(
            group, self._workspace.entries, clipboard.SESSION_TOKEN
        )
        copied = projectfile.entries_from_payload(payload)
        if copied:
            self._place_copies(
                copied,
                self._workspace.parent_of(entry),
                bindings=self._live_bindings(group),
                verb="Duplicated",
                beside=entry,
            )

    @staticmethod
    def _is_this_session(payload: dict) -> bool:
        """Whether the copy was taken by *this* running editor — which is what
        says the bindings it left in memory are the ones this payload means."""
        return projectfile.payload_session(payload) == clipboard.SESSION_TOKEN

    def _place_copies(
        self,
        copied: list[projectfile.CopiedEntry],
        target: Entry | None,
        *,
        bindings: dict[int, Entry],
        verb: str = "Pasted",
        beside: Entry | None = None,
    ) -> None:
        """Work out where every copied entry lands, then push it as one step.

        ``beside`` is the row the copies land next to — the row a paste was aimed
        at, or a duplicate's original — and the folder it shows in is where each
        copy that fits that folder is filed (:meth:`_file_copies`).

        Everything is decided here and nothing during the apply: the command
        holds finished (index, entry) placements, so its redo lands exactly what
        its first run did rather than re-deriving positions against a list that
        has moved on. Those indices are safe to hold because undo is
        last-in-first-out — anything that moved a row since is taken back before
        this step is — which is the same reasoning an undone removal restores by.
        """
        # The files the payload brought with it. A child whose own parent is in
        # the copy stays with that parent wherever it lands, and only a child
        # pasted *alone* is re-aimed at the targeted row — copying a ROM and its
        # slices onto another project must not scatter the slices over whichever
        # file happened to be right-clicked.
        carried = {
            (record.entry.kind, Workspace.path_key(record.entry.path))
            for record in copied
            if record.entry.kind in _PARENT_KINDS
        }
        # Every copied row by the position it was copied from — how a nested
        # slice finds the parent slice copied along with it.
        by_source = {
            record.source_index: record.entry
            for record in copied
            if record.source_index >= 0
        }
        placed: list[Entry] = []
        skipped: list[str] = []
        refused: list[str] = []
        # The files the copy could not bring, because a row already holds their
        # path. Their children stay behind with them: a file takes its slices in
        # both directions, so a copy of a whole ROM pasted back into the project
        # it came from adds nothing rather than a second set of its slices.
        left_behind: set[str] = set()
        # A running copy of the list, so each placement is worked out against
        # what the ones before it already added — two slices pasted together must
        # not both claim the same index.
        pending = list(self._workspace.entries)
        placements: list[tuple[int, Entry]] = []

        def place(entry: Entry) -> None:
            at = self._paste_index(entry, pending)
            pending.insert(at, entry)
            placements.append((at, entry))
            placed.append(entry)

        for record in copied:
            entry = record.entry
            key = Workspace.path_key(entry.path)
            copied_parent = (
                by_source.get(record.parent_source_index)
                if record.parent_source_index is not None
                else None
            )
            if entry.kind not in _MULTIPLE_KINDS:
                if _rows_at(pending, entry.path, (entry.kind,)):
                    skipped.append(entry.name)  # a file is its path; never twice
                    left_behind.add(key)
                    continue
            elif copied_parent is not None:
                # Nested in a slice copied along with it: it stays in that copy,
                # wherever the copy landed — or out of the paste with it.
                if not any(copied_parent is e for e in placed):
                    continue
                self._reparent(entry, copied_parent)
            elif entry.kind in _CHILD_KINDS:
                if key in left_behind:
                    continue
                # Matched by the kind of row it was cut from as well as by path:
                # a ``.pal`` can be open as a file and as a palette at once, and
                # a slice of the palette must not be adopted by the file.
                own = (entry.parent_kind, key) in carried
                # The parent slice it was copied out of, when this process
                # copied it and it is still in the list.
                live = bindings.get((record.source_index, PARENT_SLOT))
                if live is not None and not any(live is e for e in pending):
                    live = None
                parent = None if own else self._paste_host(target, record, live)
                if isinstance(parent, _Refusal):
                    refused.append(parent.reason)
                    continue
                if parent is None and entry.parent_kind is EntryKind.SLICE:
                    # Aimed at nothing, and its parent slice was not copied: the
                    # live one, else no parent at all — inert and saying why,
                    # never a slice of the file at an offset that is not a file
                    # offset.
                    parent = live
                elif parent is None:
                    parent = next(
                        iter(_rows_at(pending, entry.path, (entry.parent_kind,))),
                        None,
                    )
                if parent is not None:
                    self._reparent(entry, parent)
                elif entry.parent_kind is EntryKind.SLICE:
                    entry.parent_entry = None
                elif exists(entry.path):
                    # Pasted into a project that has never seen the file the
                    # slice cuts into: open it too, so the row arrives nested
                    # under something rather than loose beside the files. Only
                    # when the file is really there — a paste onto a machine that
                    # hasn't got it should not invent an entry that cannot load.
                    place(self._file_entry_for(entry))
            entry.name = self._free_name(entry, pending)
            place(entry)
        if not placements:
            said = [f"Already open: {', '.join(skipped)}."] if skipped else []
            self.statusBar().showMessage(
                " ".join([*said, *refused]) or "Nothing to paste here."
            )
            return
        self._rebind_copies(copied, placed, bindings)
        self._file_copies(placed, pending, beside)
        # The copy names the formats its rows want. One that is missing here is
        # news only from another window; the list already said so otherwise.
        registry = self._registry
        listed = repair_presets(self._workspace.entries, registry).missing
        known = {m.wanted for m in listed}
        lacking = repair_presets(placed, registry).missing
        self._alert_missing_presets([m for m in lacking if m.wanted not in known])
        # The first row that opens — not a palette, which is registered rather
        # than shown, the way its add is (``window._apply_add_entry``).
        first = next(
            (
                e
                for _, e in placements
                if e.kind.has_document and e.kind is not EntryKind.PALETTE
            ),
            None,
        )
        self._push_command(
            PasteEntriesCommand(
                self,
                placements,
                f"paste {self._describe(placed)}",
                activate=first,
            )
        )
        note = f" ({len(skipped)} already open)" if skipped else ""
        self.statusBar().showMessage(
            " ".join([f"{verb} {self._describe(placed)}{note}.", *refused])
        )

    def _file_copies(
        self, placed: list[Entry], pending: list[Entry], beside: Entry | None
    ) -> None:
        """Put each pasted row in the folder ``beside`` shows in, where it fits.

        A copy lands next to the row it was aimed at, so it belongs with that
        row — in its folder — when it sits in the same scope: a slice pasted
        onto a slice of the same file, a file pasted onto a file of the same
        section. One that landed elsewhere (a slice pasted onto a file row goes
        *under* the file, not beside it) is in no folder. A copy nested in
        another copy goes along with that one and is never filed itself.

        Asked against ``pending``, the list as it will be, since none of the
        copies is in the workspace yet.
        """
        folder = (
            self._workspace.folder_of(beside, self._registry)
            if beside is not None
            else None
        )
        if folder is None:
            return
        copies = {id(e) for e in placed}
        for entry in placed:
            if entry.kind in (EntryKind.FILE, EntryKind.PALETTE, EntryKind.COMPOSITE):
                parent = None
            elif entry.parent_kind is EntryKind.SLICE:
                parent = entry.parent_entry
            else:
                parent = next(
                    iter(_rows_at(pending, entry.path, (entry.parent_kind,))), None
                )
            if parent is not None and id(parent) in copies:
                continue
            if folder.anchor is not None:
                fits = parent is folder.anchor
            else:
                fits = (
                    parent is None
                    and section_kind(entry, self._registry) is folder.section
                )
            if fits:
                entry.folder = folder

    def _paste_host(
        self,
        target: Entry | None,
        record: projectfile.CopiedEntry,
        live: Entry | None,
    ) -> Entry | _Refusal | None:
        """The row a lone pasted slice or bookmark should be cut out of — or a
        :class:`_Refusal`, or ``None`` where the paste aims at nothing.

        The target names a **chain** rather than a host: the rows from the file
        its chain ends at down to the targeted row itself. The host is the row of
        that chain at the copy's own depth (``record.parent_depth``), because an
        offset is kept and so has to count from the same kind of buffer it was
        copied against. Depth 0 is the file — so a slice of a file aimed at any
        slice of it, itself included, lands beside that slice rather than inside
        it — and depth *n* the chain's slice *n* deep, which has to be a slice a
        slice can be cut from (not a map).

        A chain without that row refuses the copy, with one exception: aimed at
        ``live`` — the parent slice it was copied out of, still in the list — or
        at anything above it, it goes back into ``live``, so a nested slice pasted
        onto its own ROM's row returns to the stream it came from.

        No target, a composite, or a row whose chain reaches no file names no
        chain at all: the caller falls back to the parent the copy remembers.
        """
        root = self._workspace.root_of(target) if target is not None else None
        if root is None:
            return None
        depth = record.parent_depth
        if depth == 0:
            return root
        chain = [*reversed(self._workspace.ancestors_of(target)), target]
        host = chain[depth] if depth < len(chain) else None
        if (
            host is not None
            and host.kind is EntryKind.SLICE
            and self._can_hold_slices(host)
        ):
            return host
        if (
            live is not None
            and self._can_hold_slices(live)
            and (live is target or target in self._workspace.ancestors_of(live))
        ):
            return live
        name = f'"{record.entry.name}"'
        if host is not None and host.kind is EntryKind.SLICE:
            return _Refusal(
                f"{name} is cut from a slice's unpacked bytes, and "
                f'"{host.name}" is a map, which holds no slices.'
            )
        if depth == 1:
            onto = "a bookmark" if target.kind is EntryKind.BOOKMARK else "a file"
            return _Refusal(
                f"{name} is cut from a slice's unpacked bytes, so it can only be "
                f"pasted onto a slice, not onto {onto}."
            )
        return _Refusal(
            f"{name} is cut from the unpacked bytes of a slice {depth} levels "
            "below its file, so it can only be pasted onto a row that deep."
        )

    @staticmethod
    def _reparent(entry: Entry, parent: Entry) -> None:
        """Re-anchor a copied slice or bookmark onto ``parent``.

        Its **offsets are kept**, which is the whole use: pasting a set of slices
        onto a second dump of the same ROM is how one finds the same regions in
        it. What has to change with the parent is the file list those offsets are
        counted against — a region spread over several chips is addressed as the
        join, so a child carries its parent's whole list or means nothing
        (:attr:`~celpix.project.workspace.Entry.extra_paths`). A slice parent is
        held by identity, which is what makes the copy a nested slice of it.

        Its **level never changes**: every parent a paste hands it sits at the
        depth it was copied from (:meth:`_paste_host`) — a file for a file's
        child, a slice for a slice's. That is what keeps a kept offset
        meaningful: a file offset read as one into unpacked bytes, or the
        reverse, names bytes the copy never did.
        """
        entry.path = parent.path
        entry.extra_paths = parent.extra_paths
        entry.parent_kind = parent.kind
        entry.parent_entry = parent if parent.kind is EntryKind.SLICE else None

    def _file_entry_for(self, child: Entry) -> Entry:
        """A row for the file a pasted child cuts into — a FILE, or the
        registered PALETTE a slice of a palette file was carved from."""
        if child.parent_kind is EntryKind.PALETTE:
            return Entry(
                name=basename(child.path),
                kind=EntryKind.PALETTE,
                path=child.path,
                container_id=self._detect_palette_container(child.path),
                palette_preset_id=self._palette_import_preset_id(),
            )
        return Entry(
            name=basename(child.path),
            kind=EntryKind.FILE,
            path=child.path,
            extra_paths=child.extra_paths,
        )

    @staticmethod
    def _paste_index(entry: Entry, pending: list[Entry]) -> int:
        """Where a pasted row goes: last in its group.

        Not the offset-sorted position a freshly *carved* slice gets. A paste is
        an arrangement the user is making by hand — several rows in the order
        they copied them — and dropping each one into the middle of the existing
        list by its offset would scatter it. Last means past the whole subtree of
        the last sibling, so a row never lands between a slice and the slices
        nested in it.
        """
        if entry.kind not in _CHILD_KINDS:
            return len(pending)
        if entry.parent_kind is EntryKind.SLICE:
            parent = entry.parent_entry
            if parent is None or not any(parent is e for e in pending):
                return len(pending)
            return _subtree_end(parent, pending)
        parent = next(iter(_rows_at(pending, entry.path, (entry.parent_kind,))), None)
        if parent is not None:
            return _subtree_end(parent, pending)
        # The group is the rows under the same *kind* of parent: a ``.pal`` open
        # as a file and as a palette at once has two, one after each row.
        siblings = [
            e
            for e in _rows_at(pending, entry.path, _CHILD_KINDS)
            if e.parent_kind is entry.parent_kind
        ]
        if siblings:
            return _subtree_end(siblings[-1], pending)
        return len(pending)

    def _free_name(self, entry: Entry, pending: list[Entry]) -> str:
        """``entry``'s name, made distinct from the rows it is landing among.

        Only against its own group, and only when it collides: a slice pasted
        onto a *different* file keeps the name it was copied under, since there
        is nothing there for it to be confused with. A duplicate made in place
        always collides, which is what makes " copy" the ordinary outcome of
        Ctrl+D and an exception everywhere else.
        """
        group = self._name_group(entry, pending)
        taken = {e.name for e in group}
        if entry.name not in taken:
            return entry.name
        candidate = f"{entry.name} copy"
        n = 2
        while candidate in taken:
            candidate = f"{entry.name} copy {n}"
            n += 1
        return candidate

    @staticmethod
    def _name_group(entry: Entry, pending: list[Entry]) -> list[Entry]:
        """The rows a pasted one has to be told apart from — its siblings under
        the same parent, or the top-level rows of the same kind."""
        if entry.parent_kind is EntryKind.SLICE and entry.kind is EntryKind.SLICE:
            return [
                e
                for e in pending
                if e.parent_kind is EntryKind.SLICE
                and e.parent_entry is entry.parent_entry
            ]
        if entry.kind in _CHILD_KINDS:
            return [
                e
                for e in _rows_at(pending, entry.path, _CHILD_KINDS)
                if e.parent_kind is entry.parent_kind
            ]
        return [e for e in pending if e.kind is entry.kind]

    @staticmethod
    def _rebind_copies(
        copied: list[projectfile.CopiedEntry],
        placed: list[Entry],
        bindings: dict[tuple[int, int], Entry],
    ) -> None:
        """Point every reference a copied row holds back at an entry.

        Three kinds of row hold one: a **tilemap**, at the bank it draws, a
        **composite view**, at each of the entries its runs are assembled from
        (``docs/design/composite-entry.md``), and any row whose palette is read
        from another entry's bytes (``docs/design/palette-editing.md``). All are
        resolved the same way,
        because both are the same problem — an entry is not a value, so a copy
        cannot carry one — and two things can answer it, asked in this order:

        - the target was **copied alongside** the row, so the pasted copy of it is
          what the row should point at — a duplicated map keeps pointing at the
          bank it came with rather than reaching back past it. Matched inside the
          payload, where the recorded position and ``source_index`` are two
          numbers written against one snapshot and mean the same thing by
          construction;
        - the target is **still open here**, in which case ``bindings`` has the
          entry itself (:data:`~celpix.ui.clipboard._COPIED_BINDINGS`). Deliberately
          the object and not a position: a copy sits on the clipboard across every
          drag, close and open the user makes before pasting, and a number written
          when it was taken would by then name whatever had moved into that place.

        Anything else — a copy pasted into another window, or into the same one
        after the target was closed — resolves to nothing, and each kind degrades
        the way it already does elsewhere: a map goes **unbound** (placeholder
        cells, re-pointable, never somebody else's tiles), a composite's run
        becomes a **pad of the length it had**, so the pieces after it stay on
        the index every map addressing them expects, and a palette falls back to
        the generated default with the load's own notice.
        """
        by_source = {
            record.source_index: record.entry
            for record in copied
            if record.source_index >= 0
        }

        def target_for(record: projectfile.CopiedEntry, at: int, slot: int):
            copied_too = by_source.get(at) if at >= 0 else None
            return copied_too or bindings.get((record.source_index, slot))

        for record in copied:
            if record.entry not in placed:
                continue
            if record.tile_source is not None:
                found = target_for(record, record.tile_source_index, TILE_SLOT)
                record.entry.tile_source = (
                    replace(record.tile_source, entry=found)
                    if found is not None
                    else None
                )
            pending = record.entry.pending_palette
            if pending is not None and record.palette_source_index is not None:
                # The palette's own reference, resolved by the same two answers.
                # Left naming nothing where neither can: the restore then reports
                # it and the row opens on the generated default palette.
                found = target_for(record, record.palette_source_index, PALETTE_SLOT)
                pending.entry = found
                record.entry.palette_entry = found
            if record.entry.pieces:
                record.entry.pieces = tuple(
                    replace(piece, entry=target_for(record, at, slot))
                    for slot, (piece, at) in enumerate(
                        zip(record.entry.pieces, record.piece_sources, strict=True)
                    )
                )
            # The third reference, resolved by the same two answers. One that
            # resolves to nothing is **dropped** rather than left: a binding
            # with no entry reads as "this file", which would quietly decode
            # against the wrong bytes, where an unbound input opens the entry
            # degraded and says what to bind.
            for n, (plugin_id, key, at) in enumerate(record.input_sources):
                found = target_for(record, at, INPUT_SLOT_BASE - n)
                bindings = dict(record.entry.inputs.get(plugin_id, {}))
                if found is None:
                    bindings.pop(key, None)
                elif key in bindings:
                    bindings[key] = replace(bindings[key], entry=found)
                record.entry.inputs = with_bindings(record.entry, plugin_id, bindings)

    # -- the undo command's two directions --------------------------------------
    def _apply_paste_entries(
        self, placements: list[tuple[int, Entry]], activate: Entry | None
    ) -> None:
        """Insert the pasted rows at their recorded positions and show the first.

        Ascending order, like an undone removal: a file goes back before the
        slices that nest under it, so the panel has something to hang them on as
        they arrive.
        """
        for index, entry in sorted(placements, key=lambda pair: pair[0]):
            self._workspace.insert(entry, min(index, len(self._workspace.entries)))
        self._settle_formats([e for _, e in placements])
        self._sync_locate_action()
        # Asked once the rows are in: it is their arrival that gives a map back
        # the art it was bound to, exactly as a restore does.
        self._reresolve_bound_art(self._maps_drawing_from([e for _, e in placements]))
        if activate is not None:
            self._activate_entry(activate)

    def _apply_unpaste_entries(self, placements: list[tuple[int, Entry]]) -> None:
        """Take the pasted rows back out — the command's undo.

        Reverse order, each row taken out **alone**: a file the paste opened may
        have adopted a slice or bookmark already in the list (one whose file was
        not open), and closing it the ordinary way would take that row too —
        while the redo puts back only the placements. The paste's own children
        are placements of their own, so they go on their own turn.
        """
        for _index, entry in reversed(placements):
            if entry in self._workspace.entries:
                self._apply_close_entry(entry, with_children=False)
