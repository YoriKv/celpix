"""Folders in the files pane: making, naming, filling and removing them.

The window's half of :mod:`celpix.project.folders`. The panel reports a gesture
— a drop, Group in New Folder, a Move to Folder row, Delete on a folder — and
everything here turns it into one change to the model, taken as a snapshot on
either side and pushed as a single :class:`~celpix.ui.undo_commands.
FolderLayoutCommand`, whose apply restores a snapshot and has the panel follow
(:meth:`~celpix.ui.file_list_panel.FileListPanel.reconcile`). Nothing here moves
a row by hand: where every row goes is the model's layout, read in one pass.

The one gesture that is *not* a folder change is a single entry dropped among
the rows it already sits with. That is the reorder it always was, and stays the
:class:`~celpix.ui.undo_commands.ReorderEntryCommand` a Move Up makes.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from celpix.core.capabilities import ContentKind
from celpix.project.workspace import Entry, Folder, FolderLayout, FolderSnapshot
from celpix.ui.undo_commands import FolderLayoutCommand
from celpix.ui.widgets import counted

if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object

#: What a new folder is called until the user names it — which the inline
#: editor, opened on it straight away, invites them to do at once.
NEW_FOLDER_NAME = "New Folder"


class EntryFoldersMixin(_Host):
    """The files pane's folders; see the module docstring."""

    def _wire_entry_folders(self) -> None:
        """Connect the panel's folder gestures, and hand it the model's layout."""
        panel = self._files_panel
        panel.set_folder_layout(self._folder_rows)
        panel.rows_dropped.connect(self._drop_rows)
        panel.group_requested.connect(self._group_in_new_folder)
        panel.move_to_folder_requested.connect(self._move_rows_to_folder)
        panel.new_folder_requested.connect(self._new_folder_in)
        panel.remove_folders_requested.connect(self._remove_folders)
        panel.folder_rename_committed.connect(self._rename_folder)

    def _folder_rows(self) -> FolderLayout:
        """Where every row of the list goes, as the model says."""
        return self._workspace.folder_layout_rows(self._registry)

    def _apply_folder_layout(self, snapshot: FolderSnapshot) -> None:
        """One direction of a folder step: the model put back, the panel after."""
        self._workspace.restore_folder_layout(snapshot)
        self._files_panel.reconcile()

    def _change_folders(self, text: str, change: Callable[[], None]) -> bool:
        """Run ``change`` on the model and push it as one undo step; False when
        it changed nothing, and then nothing is pushed.

        The change runs here, between the two snapshots, rather than inside the
        command: it is the model's own operation and the snapshot after it is
        the state the redo restores — which is also what the push's first redo
        does, putting the panel in step.
        """
        ws = self._workspace
        before = ws.folder_layout()
        change()
        after = ws.folder_layout()
        if after == before:
            return False
        self._push_command(FolderLayoutCommand(self, text, before=before, after=after))
        return True

    # -- the gestures ----------------------------------------------------------
    def _move_folders(self, folders: list[Folder], orders: list[list[Folder]]) -> None:
        """The folder half of a one-step move: each set of sibling folders laid
        out in its new order, as one folder step. The orders are the panel's
        (:meth:`~celpix.ui.file_list_panel.FileListPanel.folder_move_orders`)."""
        text = (
            f'move folder "{folders[0].name}"'
            if len(folders) == 1
            else f"move {len(folders)} folders"
        )

        def change() -> None:
            for order in orders:
                self._workspace.order_folders(order)

        self._change_folders(text, change)

    def _drop_rows(
        self, rows: list[Entry | Folder], folder: Folder | None, before: object
    ) -> None:
        """A finished drag: ``rows`` into ``folder`` (None: their scope's root),
        in front of ``before`` (None: last)."""
        if self._applying_undo:
            return
        layout = self._folder_rows()
        first = rows[0]
        home = folder if folder is not None else layout.scope[first]
        if (
            len(rows) == 1
            and isinstance(first, Entry)
            and layout.container[first] is home
            and not isinstance(before, Folder)
        ):
            self._reorder_entry(first, before)
            return
        if folder is not None:
            text = f'move to "{folder.name}"'
        elif any(isinstance(layout.container[row], Folder) for row in rows):
            text = "move out of folder"
        else:
            text = f"move {counted(len(rows), 'row')}"
        self._change_folders(
            text,
            lambda: self._workspace.move_rows(
                rows, folder, before, registry=self._registry
            ),
        )

    def _group_in_new_folder(self, rows: list[Entry | Folder]) -> None:
        """Gather ``rows`` — side by side in one group — into a new folder made
        there, then open its name for editing."""
        if self._applying_undo or not rows:
            return
        ws = self._workspace
        container = self._folder_rows().container[rows[0]]
        made: list[Folder] = []

        def group() -> None:
            folder = self._add_folder_in(container)
            ws.move_rows(rows, folder, None, registry=self._registry)
            made.append(folder)

        if self._change_folders(f'group in "{NEW_FOLDER_NAME}"', group):
            self._files_panel.begin_folder_rename(made[0])

    def _new_folder_in(self, container: object) -> None:
        """An empty folder inside ``container`` — a folder, or a section heading
        — named by the user straight away."""
        if self._applying_undo:
            return
        made: list[Folder] = []
        if self._change_folders(
            "new folder", lambda: made.append(self._add_folder_in(container))
        ):
            self._files_panel.begin_folder_rename(made[0])

    def _add_folder_in(self, container: object) -> Folder:
        """A new folder directly inside ``container``, which is a folder, an
        anchor entry, or a section kind — a ``ContentKind`` arrives through a
        Qt signal flattened to its string, so it is parsed back here."""
        ws = self._workspace
        if isinstance(container, Folder):
            return ws.add_folder(NEW_FOLDER_NAME, parent=container)
        if isinstance(container, Entry):
            return ws.add_folder(NEW_FOLDER_NAME, anchor=container)
        return ws.add_folder(NEW_FOLDER_NAME, section=ContentKind(container))

    def _move_rows_to_folder(
        self, rows: list[Entry | Folder], folder: Folder | None
    ) -> None:
        """Move to Folder: ``rows`` last into ``folder``, or out of folders."""
        if self._applying_undo or not rows:
            return
        self._change_folders(
            f'move to "{folder.name}"' if folder is not None else "move out of folder",
            lambda: self._workspace.move_rows(
                rows, folder, None, registry=self._registry
            ),
        )

    def _remove_folders(self, folders: list[Folder]) -> None:
        """Take ``folders`` away, their rows moving up a level. Asks nothing:
        no entry goes with them, and the step is one undo away."""
        if self._applying_undo or not folders:
            return
        ws = self._workspace

        def remove() -> None:
            for folder in folders:
                ws.remove_folder(folder)

        self._change_folders(
            f'remove folder "{folders[0].name}"'
            if len(folders) == 1
            else f"remove {counted(len(folders), 'folder')}",
            remove,
        )

    def _rename_folder(self, folder: Folder, name: str) -> None:
        if self._applying_undo:
            return

        def rename() -> None:
            folder.name = name

        self._change_folders("rename folder", rename)
