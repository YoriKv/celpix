"""A project file survives a failed save, and a load names what it left out."""

from __future__ import annotations

import json
import os

import pytest

from celpix.project import projectfile
from celpix.project.projectfile import load_project, save_project
from celpix.project.workspace import Workspace
from celpix.ui.main_window import MainWindow


def test_a_failed_save_leaves_the_previous_project_whole(tmp_path, monkeypatch) -> None:
    (tmp_path / "a.bin").write_bytes(b"\x00" * 64)
    ws = Workspace()
    ws.open_file(str(tmp_path / "a.bin"))
    project = tmp_path / "p.celpix"
    save_project(ws, str(project))
    good = project.read_bytes()

    # A document that stops serializing partway through.
    monkeypatch.setattr(
        projectfile, "project_dict", lambda *a, **k: {"version": 9, "entries": {1, 2}}
    )
    with pytest.raises(TypeError):
        save_project(ws, str(project))
    assert project.read_bytes() == good
    monkeypatch.undo()

    # A disk that fails while the bytes are going out.
    ws.entries[0].name = "renamed"
    real_fdopen = os.fdopen

    class Full:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def write(self, data):
            self.handle.write(data[: len(data) // 2])
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda *a, **k: Full(real_fdopen(*a, **k)))
    with pytest.raises(OSError, match="No space"):
        save_project(ws, str(project))
    assert project.read_bytes() == good
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.bin", "p.celpix"]


def test_a_load_names_the_entries_it_skipped(tmp_path) -> None:
    project = tmp_path / "p.celpix"
    entries = [
        {"kind": "file", "name": "no path"},
        {"kind": "file", "path": "x.bin"},
        "not a record",
        {"kind": "slice", "name": 5, "path": ""},
    ]
    project.write_text(json.dumps({"version": 9, "entries": entries}), "utf-8")

    loaded = load_project(str(project))
    assert [entry.name for entry in loaded.entries] == ["x.bin"]
    assert [(s.position, s.name) for s in loaded.skipped] == [
        (0, "no path"),
        (2, None),
        (3, None),
    ]
    assert "path" in loaded.skipped[0].reason
    assert "object" in loaded.skipped[1].reason


def test_opening_a_project_tells_the_person_what_was_skipped(
    qtbot, tmp_path, captured_alerts
) -> None:
    (tmp_path / "x.bin").write_bytes(b"\x00" * 64)
    project = tmp_path / "p.celpix"
    entries = [{"kind": "file", "name": "no path"}, {"kind": "file", "path": "x.bin"}]
    project.write_text(json.dumps({"version": 9, "entries": entries}), "utf-8")

    window = MainWindow()
    qtbot.addWidget(window)
    window.open_project(str(project))
    skipped = [
        message for _title, message in captured_alerts if "not loaded" in message
    ]
    assert len(skipped) == 1
