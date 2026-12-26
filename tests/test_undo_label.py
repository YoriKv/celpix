"""The Edit menu's Undo/Redo labels name a step whose text holds an "&"."""

from __future__ import annotations

from celpix.ui.main_window import MainWindow


def test_an_ampersand_in_a_file_name_is_drawn_not_taken_as_a_shortcut(
    qtbot, tmp_path
) -> None:
    source = tmp_path / "R&D Tom & Jerry.sfc"
    source.write_bytes(bytes(256))
    window = MainWindow()
    qtbot.addWidget(window)
    window.open_paths([(str(source), None)])

    assert window._undo_action.text().endswith("R&&D Tom && Jerry.sfc")
    window._undo_step()
    assert window._redo_action.text().endswith("R&&D Tom && Jerry.sfc")
    assert window._undo_action.text() == "Undo"
