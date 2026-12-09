"""Folders in the open-entries list: a user's grouping of rows, nothing more.

A :class:`Folder` gathers rows of the Files list that already sit side by side —
files under one section heading, or one file's slices and bookmarks — so a
project of hundreds of rows can be organised by hand
(``docs/design/entry-folders.md``). It is **not an entry**: it never enters
:attr:`~celpix.project.workspace.Workspace.entries`, holds no bytes and changes
nothing about what any entry reads, so everything that walks the entries stays
as it is and the flat list's order keeps its one meaning.

Every folder has a **scope** — the section heading it sits under, or the row
whose children it groups — and a nested folder shares its parent's. A row can
only be filed in a folder of its own scope: grouping never moves a slice off its
file or a file into another section.

Which folder a row shows in is decided each time it is asked
(:meth:`FolderMixin.folder_of`) rather than kept in step: an entry remembers the
folder it was put in, and that folder applies only while it is listed, its
scope is alive and the row still belongs to that scope. Everything else — a
composite whose format moved it to the Palettes, a folder whose file was closed —
simply shows the row at the root of its group, and the remembered folder comes
back by itself when an undo puts the world back.

Mixed into :class:`~celpix.project.workspace.Workspace`, whose ``entries``,
``parent_of`` and ``reorder`` it uses.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from os.path import abspath, normcase
from typing import TYPE_CHECKING, Union

from celpix.core.capabilities import ContentKind
from celpix.project.entry import Entry, EntryKind

if TYPE_CHECKING:
    from celpix.plugins.registry import Registry

__all__ = [
    "ANCHOR_KINDS",
    "Container",
    "Folder",
    "FolderLayout",
    "FolderMixin",
    "FolderSnapshot",
    "Row",
    "Scope",
    "folder_scope",
]

#: The kinds whose children a folder can gather — the rows that have children.
ANCHOR_KINDS = (EntryKind.FILE, EntryKind.PALETTE, EntryKind.SLICE)


@dataclass(eq=False)  # identity: two folders may share a name and a scope
class Folder:
    """A named group of rows; see the module docs.

    Exactly one of ``section`` and ``anchor`` is set — the folder's **scope** —
    and a nested folder carries the same one as its ``parent``.
    """

    name: str
    # A top-level folder: the section heading it sits under.
    section: ContentKind | None = None
    # Or the FILE/PALETTE/SLICE row whose children it groups.
    anchor: Entry | None = None
    # The enclosing folder, of the same scope; None at the root of the scope.
    parent: Folder | None = None


#: What a folder groups within: a section heading, or the row whose children
#: it gathers (a file, a palette file, or a slice).
Scope = Union[ContentKind, Entry]  # noqa: UP007 — a runtime alias, read on 3.10
#: One row of the list as the tree shows it.
Row = Union[Entry, Folder]  # noqa: UP007
#: What a row sits directly inside: its scope's root, or a folder of that scope.
Container = Union[ContentKind, Entry, Folder]  # noqa: UP007


def folder_scope(folder: Folder) -> Scope:
    """``folder``'s scope — whichever of its two fields is set."""
    if (folder.section is None) == (folder.anchor is None):
        raise ValueError(f"folder {folder.name!r} needs exactly one scope")
    return folder.section if folder.section is not None else folder.anchor


@dataclass(frozen=True)
class FolderSnapshot:
    """Everything a folder gesture can change, frozen — one side of an undo step.

    The whole flat entry order rides along because a move into a folder places
    the rows with :meth:`~celpix.project.workspace.Workspace.reorder`, and only
    the full list puts that back exactly.
    """

    order: tuple[Entry, ...]
    entry_folders: tuple[Folder | None, ...]  # parallel to ``order``
    folders: tuple[Folder, ...]
    folder_state: tuple[tuple[str, Folder | None], ...]  # parallel to ``folders``


@dataclass
class FolderLayout:
    """The Files list as the tree shows it: every container's rows, in order.

    ``rows`` maps a container — a section kind, an anchor entry, or a folder — to
    its rows, folders first (in the workspace's folder order) and then entries
    (in flat-list order). ``container`` is the same answer read the other way,
    and ``scope`` names each row's scope. Only live folders appear.
    """

    rows: dict[Container, list[Row]]
    container: dict[Row, Container]
    scope: dict[Row, Scope]

    def folders_in(self, scope: Scope) -> list[Folder]:
        """The live folders of ``scope``, each before the folders inside it."""
        out: list[Folder] = []

        def walk(container: Container) -> None:
            for row in self.rows.get(container, ()):
                if isinstance(row, Folder):
                    out.append(row)
                    walk(row)

        walk(scope)
        return out

    def entries_in(self, container: Container) -> list[Entry]:
        """The entry rows directly inside ``container``, in order."""
        return [row for row in self.rows.get(container, ()) if isinstance(row, Entry)]


def _section_kind(entry: Entry, registry: Registry | None) -> ContentKind:
    """:func:`~celpix.project.workspace.section_kind`, which lives with the
    workspace this module is mixed into — imported late, as the two are."""
    from celpix.project.workspace import section_kind  # noqa: PLC0415 — circular

    return section_kind(entry, registry)


class FolderMixin:
    """The workspace's folders; see the module docs."""

    entries: list[Entry]
    folders: list[Folder]

    def parent_of(self, entry: Entry) -> Entry | None:  # pragma: no cover
        raise NotImplementedError  # supplied by Workspace

    def reorder(self, entry: Entry, before: Entry | None) -> bool:  # pragma: no cover
        raise NotImplementedError  # supplied by Workspace

    # -- what is where -------------------------------------------------------
    def _live_folders(self, present: set[int]) -> set[int]:
        """The ids of the folders that are listed and whose scope is alive —
        ``present`` being the ids of the entries in the list.

        A folder is live when its anchor (if it has one) is in the list and its
        parent, if any, is live and of the same scope. Everything else is
        dormant: kept, neither shown nor saved, and live again as soon as what it
        hangs from comes back.
        """
        listed = {id(f) for f in self.folders}
        verdict: dict[int, bool] = {}

        def live(folder: Folder, trail: frozenset[int]) -> bool:
            key = id(folder)
            if key in verdict:
                return verdict[key]
            if key in trail or key not in listed:
                return False
            ok = folder.anchor is None or id(folder.anchor) in present
            if ok and folder.parent is not None:
                ok = folder_scope(folder.parent) is folder_scope(folder) and live(
                    folder.parent, trail | {key}
                )
            verdict[key] = ok
            return ok

        return {id(f) for f in self.folders if live(f, frozenset())}

    def folder_of(
        self, entry: Entry, registry: Registry | None = None
    ) -> Folder | None:
        """The folder ``entry``'s row shows in, or None for the root of its group.

        ``entry.folder`` when that folder is live and its scope is the one the
        row belongs to now; None otherwise, with ``entry.folder`` left alone —
        which is what lets an undo that restores the scope restore the folder.
        """
        folder = entry.folder
        if folder is None:
            return None
        if id(folder) not in self._live_folders({id(e) for e in self.entries}):
            return None
        parent = self.parent_of(entry)
        if folder.anchor is not None:
            fits = parent is folder.anchor
        else:
            fits = parent is None and _section_kind(entry, registry) is folder.section
        return folder if fits else None

    def folder_layout_rows(self, registry: Registry | None = None) -> FolderLayout:
        """Every container's rows in display order — one pass over the list.

        Parents are looked up through an index built here rather than through
        :meth:`parent_of`, whose path match is a scan of the list: asked per row
        of a project of several hundred, that would be quadratic.
        """
        present = {id(e) for e in self.entries}
        by_path: dict[tuple[EntryKind, str], Entry] = {}
        for entry in self.entries:
            if entry.kind in (EntryKind.FILE, EntryKind.PALETTE):
                by_path.setdefault((entry.kind, _path_key(entry.path)), entry)

        def parent(entry: Entry) -> Entry | None:
            # The answer :meth:`Workspace.parent_of` gives, from the index.
            if entry.kind in (EntryKind.FILE, EntryKind.PALETTE, EntryKind.COMPOSITE):
                return None
            if entry.parent_kind is EntryKind.SLICE:
                held = entry.parent_entry
                return held if held is not None and id(held) in present else None
            return by_path.get((entry.parent_kind, _path_key(entry.path)))

        live = self._live_folders(present)
        rows: dict[Container, list[Row]] = {}
        container: dict[Row, Container] = {}
        scope: dict[Row, Scope] = {}
        for folder in self.folders:
            if id(folder) not in live:
                continue
            own = folder_scope(folder)
            home: Container = folder.parent if folder.parent is not None else own
            rows.setdefault(home, []).append(folder)
            container[folder] = home
            scope[folder] = own
        for entry in self.entries:
            above = parent(entry)
            own = above if above is not None else _section_kind(entry, registry)
            folder = entry.folder
            home = own
            if folder is not None and id(folder) in live:
                if folder_scope(folder) is own:
                    home = folder
            rows.setdefault(home, []).append(entry)
            container[entry] = home
            scope[entry] = own
        return FolderLayout(rows=rows, container=container, scope=scope)

    # -- changing them -------------------------------------------------------
    def add_folder(
        self,
        name: str,
        *,
        section: ContentKind | None = None,
        anchor: Entry | None = None,
        parent: Folder | None = None,
    ) -> Folder:
        """A new, empty folder, last among its siblings.

        Given a ``parent``, the scope is the parent's, and restating a different
        one is refused; otherwise exactly one of ``section`` and ``anchor``.
        """
        if parent is not None:
            if parent not in self.folders:
                raise ValueError(f"folder {parent.name!r} is not in the list")
            own = folder_scope(parent)
            if (section is not None and section is not own) or (
                anchor is not None and anchor is not own
            ):
                raise ValueError("a nested folder shares its parent's scope")
            section, anchor = parent.section, parent.anchor
        if anchor is not None and anchor.kind not in ANCHOR_KINDS:
            raise ValueError(f"a {anchor.kind.name} row holds no children to group")
        folder = Folder(name, section=section, anchor=anchor, parent=parent)
        folder_scope(folder)  # exactly one scope, or a loud failure here
        self.folders.append(folder)
        return folder

    def move_rows(
        self,
        rows: Iterable[Row],
        folder: Folder | None,
        before: Row | None,
        *,
        registry: Registry | None = None,
    ) -> None:
        """File ``rows`` into ``folder`` (None: the root of their scope), landing
        in front of ``before`` (None: last).

        ``rows`` are shown entries and/or folders of one scope. Entries take the
        folder and are placed with :meth:`reorder`, keeping their relative order;
        in front of a *folder* they land first among the destination's entries,
        since folders always show first. Folders take ``folder`` as their parent
        and move in front of ``before`` when it is a folder, else to the end.

        ``registry`` is what files a composite under its section, as everywhere
        (:func:`~celpix.project.workspace.section_kind`).

        A row whose folder — or any folder above it — is moving too travels
        inside that folder and is not filed itself: a Shift-range over an
        expanded folder picks its rows along with it, and filing them beside it
        would empty it.

        The UI refuses every gesture that would break the rules before calling,
        so a row of another scope, a folder moved into itself or its own
        descendant, or a ``before`` that is not in the destination is a bug: it
        raises, and nothing has changed.
        """
        rows = list(rows)
        if not rows:
            return
        layout = self.folder_layout_rows(registry)
        if any(row not in layout.scope for row in rows):
            raise ValueError("only rows the list shows can be moved")
        scope = layout.scope[rows[0]]
        if any(layout.scope[row] is not scope for row in rows):
            raise ValueError("rows of different scopes cannot share a folder")
        if folder is not None and layout.scope.get(folder) is not scope:
            raise ValueError(f"folder {folder.name!r} is not shown in this scope")
        moving = {id(row) for row in rows}
        node = folder
        while node is not None:
            if id(node) in moving:
                raise ValueError("a folder cannot move into itself or its contents")
            node = node.parent
        destination: Container = folder if folder is not None else scope
        if before is not None and (
            id(before) in moving or layout.container.get(before) is not destination
        ):
            raise ValueError("the row to land in front of is not in the destination")

        def carried(row: Row) -> bool:
            holder = layout.container.get(row)
            while isinstance(holder, Folder):
                if id(holder) in moving:
                    return True
                holder = layout.container.get(holder)
            return False

        moving = {id(row) for row in rows if not carried(row)}

        entries = [e for e in self.entries if id(e) in moving]
        if entries:
            anchor: Entry | None = None
            if isinstance(before, Entry):
                anchor = before
            elif isinstance(before, Folder):
                # First among the destination's entries: in front of the first
                # one that is staying there.
                anchor = next(
                    (e for e in layout.entries_in(destination) if id(e) not in moving),
                    None,
                )
            for entry in entries:
                entry.folder = folder
            # A folder named and no entry to land in front of: the moved rows
            # are all the destination's entries, already in their own order.
            if anchor is not None or not isinstance(before, Folder):
                for entry in entries:
                    self.reorder(entry, anchor)

        folders = [f for f in self.folders if id(f) in moving]
        if folders:
            rest = [f for f in self.folders if id(f) not in moving]
            at = (
                next(i for i, f in enumerate(rest) if f is before)
                if isinstance(before, Folder)
                else len(rest)
            )
            rest[at:at] = folders
            for moved in folders:
                moved.parent = folder
            self.folders[:] = rest

    def remove_folder(self, folder: Folder) -> None:
        """Take ``folder`` out of the list, handing its rows to its parent.

        Removing a folder never removes an entry: the rows it held move up one
        level, entries and nested folders alike.
        """
        if folder not in self.folders:
            raise ValueError(f"folder {folder.name!r} is not in the list")
        for entry in self.entries:
            if entry.folder is folder:
                entry.folder = folder.parent
        for child in self.folders:
            if child.parent is folder:
                child.parent = folder.parent
        self.folders.remove(folder)

    def order_folders(self, order: list[Folder]) -> bool:
        """Lay sibling folders out in ``order``; False when that is the order
        they already have.

        ``order`` is every folder of one container: one parent, and one scope.
        They keep the slots they hold in :attr:`folders` and only trade places
        among them, so a folder of another container interleaved with them in the
        list stays where it is. Folders of different containers are a bug, and
        raise.
        """
        if not order:
            return False
        first = order[0]
        key = (first.parent, folder_scope(first))
        if any((f.parent, folder_scope(f)) != key for f in order):
            raise ValueError("folders to order do not share one container")
        chosen = set(map(id, order))
        slots = [at for at, f in enumerate(self.folders) if id(f) in chosen]
        if len(slots) != len(order):
            raise ValueError("a folder to order is not in the list, or named twice")
        if all(self.folders[at] is f for at, f in zip(slots, order, strict=True)):
            return False
        for at, folder in zip(slots, order, strict=True):
            self.folders[at] = folder
        return True

    def folder_layout(self) -> FolderSnapshot:
        """Everything :meth:`restore_folder_layout` needs to put back exactly."""
        return FolderSnapshot(
            order=tuple(self.entries),
            entry_folders=tuple(e.folder for e in self.entries),
            folders=tuple(self.folders),
            folder_state=tuple((f.name, f.parent) for f in self.folders),
        )

    def restore_folder_layout(self, snapshot: FolderSnapshot) -> None:
        """Put the folders, every entry's folder and the flat order back.

        The list need not hold the entries the snapshot was taken over. Undo
        takes back every step that added or removed one, but some entries join
        outside it — a ``.pal`` registered as it is applied, a file opened for a
        composite's pieces — and an undo after one of those is still expected
        use. So the folders, their names and parents come back whole; every
        snapshot entry still in the list gets its folder back; and for the order,
        those entries take — in snapshot order — the slots they hold now, while
        an entry the snapshot does not know keeps its slot.
        """
        present = {id(e) for e in self.entries}
        known = [e for e in snapshot.order if id(e) in present]
        chosen = {id(e) for e in known}
        slots = [at for at, e in enumerate(self.entries) if id(e) in chosen]
        for at, entry in zip(slots, known, strict=True):
            self.entries[at] = entry
        for entry, folder in zip(snapshot.order, snapshot.entry_folders, strict=True):
            if id(entry) in present:
                entry.folder = folder
        self.folders[:] = snapshot.folders
        for folder, (name, parent) in zip(
            snapshot.folders, snapshot.folder_state, strict=True
        ):
            folder.name = name
            folder.parent = parent


def _path_key(path: str) -> str:
    """:meth:`~celpix.project.workspace.Workspace.path_key`, which this module
    cannot import from the workspace it is mixed into."""
    return normcase(abspath(path))
