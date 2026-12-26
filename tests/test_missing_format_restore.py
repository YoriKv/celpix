"""A format that is not installed: shown through a stand-in, never forgotten.

The entry remembers what it wanted, a save writes that, and the next repair pass
(a plugin refresh) puts it back once the registry has it.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from celpix.core.capabilities import ContentKind
from celpix.core.document import ViewOptions
from celpix.core.errors import Stage
from celpix.plugins.builtins._cell_layout import SIDE_INPUT
from celpix.plugins.builtins.tilemap_codec import TILEMAP_ENGINE
from celpix.plugins.discovery import load_user_plugins, project_plugin_dir
from celpix.plugins.registry import Registry, default_registry
from celpix.project.inputs import RegionBinding
from celpix.project.projectfile import load_project, project_dict, save_project
from celpix.project.standins import land_format
from celpix.project.workspace import (
    EntrySession,
    FileStages,
    Workspace,
    repair_presets,
    slice_of,
)
from celpix.ui.file_stages import FileStageRows
from celpix.ui.main_window import MainWindow

PIXEL = "preset.pixel.custom"
PALETTE = "preset.palette.custom"
TILEMAP = "preset.tilemap.custom"
SCHEME = "compression.custom"
FALLBACK = "preset.pixel.snes-4bpp"
# What gives the cell format an input to bind.
SIDE = {"side_fields": "ovh. ippp", "side_cells": 2}


def _whole_registry() -> Registry:
    """The built-ins plus one format of each kind that ``default_registry`` lacks."""
    registry = default_registry()
    for wanted, like in (
        (PIXEL, "preset.pixel.gb-2bpp"),
        (PALETTE, "preset.palette.rgb888"),
        (TILEMAP, "preset.tilemap.gb-bg"),
    ):
        preset = registry.preset(like)
        params = preset.params | (SIDE if wanted == TILEMAP else {})
        registry.register_preset(replace(preset, id=wanted, params=params))
    lz2 = registry.plugin(Stage.COMPRESSION, "compression.lz2")

    class Scheme(type(lz2)):
        info = replace(lz2.info, id=SCHEME)

    registry.register(Scheme())
    return registry


def _project(tmp_path) -> Workspace:
    """One entry of each kind that names a format of its own, on a custom one."""
    rom = tmp_path / "rom.bin"
    rom.write_bytes(bytes(range(256)) * 64)
    pal = tmp_path / "colors.pal"
    pal.write_bytes(bytes(range(96)))
    ws = Workspace()
    file = ws.open_file(str(rom))
    file.session = EntrySession(
        pixel_preset_id=PIXEL,
        palette_preset_id=PALETTE,
        preview_compression_id=SCHEME,
        palette_view_preset_id=PALETTE,
    )
    file.pending_view = ViewOptions(tile_offset=1500, byte_nudge=3, palette_row=20)
    cut = ws.add_slice(file.path, "map", 0, 64)
    cut.content_kind = ContentKind.TILEMAP
    cut.tilemap_preset_id = TILEMAP
    cut.session = EntrySession("preset.pixel.gb-2bpp", "preset.palette.rgb888")
    cut.inputs = {TILEMAP_ENGINE: {SIDE_INPUT: RegionBinding(offset=64, length=32)}}
    ws.add_palette(str(pal), PALETTE)
    ws.set_current(file)
    return ws


def _formats(ws: Workspace) -> list[tuple]:
    file, cut, palette = ws.entries
    s = file.session
    return [
        (s.pixel_preset_id, s.palette_preset_id, s.palette_view_preset_id),
        s.preview_compression_id,
        cut.tilemap_preset_id,
        palette.palette_preset_id,
    ]


def test_every_field_comes_back_with_its_format(tmp_path) -> None:
    ws = _project(tmp_path)
    wanted = _formats(ws)

    broken = repair_presets(ws.entries, default_registry())
    assert _formats(ws) == [
        (FALLBACK, "preset.palette.bgr555", "preset.palette.bgr555"),
        "compression.none",
        "preset.tilemap.snes-bg",
        "preset.palette.bgr555",
    ]
    assert {m.wanted for m in broken.missing} == {PIXEL, PALETTE, TILEMAP, SCHEME}
    assert broken.restored == []

    fixed = repair_presets(ws.entries, _whole_registry())
    assert _formats(ws) == wanted
    assert fixed.missing == []
    assert {m.wanted for m in fixed.restored} == {PIXEL, PALETTE, TILEMAP, SCHEME}
    assert repair_presets(ws.entries, _whole_registry()).restored == []


def test_a_format_the_user_picked_meanwhile_stands(tmp_path) -> None:
    ws = _project(tmp_path)
    session = ws.entries[0].session
    repair_presets(ws.entries, default_registry())
    session.pixel_preset_id = "preset.pixel.gb-2bpp"

    repair_presets(ws.entries, _whole_registry())
    assert session.pixel_preset_id == "preset.pixel.gb-2bpp"
    assert "pixel_preset_id" not in session.stand_ins


def test_a_save_while_missing_changes_nothing_in_the_file(tmp_path) -> None:
    """Formats, the tilemap slice's bindings, and the view a stand-in would clamp."""
    whole = _whole_registry()
    path = tmp_path / "p.celpix"
    save_project(_project(tmp_path), str(path), whole)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["entries"][1]["inputs"]

    loaded = load_project(str(path))
    ws = Workspace()
    lacking = default_registry()
    repair_presets(loaded.entries, lacking)
    ws.replace(loaded.entries, loaded.current)
    assert project_dict(ws, str(path), lacking) == written

    repair_presets(ws.entries, whole)
    assert ws.entries[1].inputs
    assert project_dict(ws, str(path), whole) == written


def test_a_landed_format_is_a_choice_unless_it_is_the_stand_in_in_place() -> None:
    registry = default_registry()
    session = EntrySession(pixel_preset_id=PIXEL, palette_preset_id=PALETTE)

    def land(wanted: str) -> str | None:
        land_format(session, "pixel_preset_id", wanted, registry)
        record = session.stand_ins.get("pixel_preset_id")
        return record.wanted if record is not None else None

    assert land(PIXEL) == PIXEL  # an undo reaching a format that has gone
    assert land(FALLBACK) == PIXEL  # nothing moved
    assert land("preset.pixel.gb-2bpp") is None
    assert land(FALLBACK) is None  # picked, this time


# -- the window -----------------------------------------------------------


class Hack:
    """A window on a project whose formats are data presets in its ``plugins/``,
    where taking one away and putting it back is a file rename."""

    def __init__(self, qtbot, tmp_path) -> None:
        self.plugins = tmp_path / "plugins"
        for kind, params in (
            (
                "pixel",
                'engine_id = "codec.pixel.planar"\n[params]\n'
                "bpp = 1\nplanes = [ { base = 0, stride = 1 } ]\n",
            ),
            (
                "palette",
                'engine_id = "codec.palette.mask"\n[params]\nbytes_per_entry = 3\n'
                'byte_order = "big"\nfields = "rrrr rrrr gggg gggg bbbb bbbb"\n',
            ),
            (
                "tilemap",
                'engine_id = "codec.tilemap.packed"\n[params]\nbytes = 1\n'
                'endian = "little"\nfields = "iiii iiii"\n'
                'side_fields = "ovh. ippp"\nside_cells = 2\n',
            ),
        ):
            folder = self.plugins / kind
            folder.mkdir(parents=True)
            head = f'id = "preset.{kind}.custom"\nname = "Custom"\n'
            (folder / "custom.toml").write_text(head + params)

        def reload(project_path=None):
            registry = default_registry()
            root = project_plugin_dir(project_path)
            return registry, load_user_plugins(registry, [root] if root else [])

        self.path = tmp_path / "p.celpix"
        ws = _project(tmp_path)
        ws.entries[0].session.preview_compression_id = "compression.none"
        whole, _ = reload(str(self.path))
        save_project(ws, str(self.path), whole)
        self.window = MainWindow(registry=reload()[0], reload_plugins=reload)
        qtbot.addWidget(self.window)

    def take_away(self) -> None:
        self.plugins.rename(self.plugins.with_name("gone"))

    def put_back(self) -> None:
        self.plugins.with_name("gone").rename(self.plugins)

    def refresh(self) -> None:
        self.window._refresh_plugins()

    @property
    def entries(self):
        return self.window._workspace.entries

    def saved(self) -> dict:
        self.window._save_project_to(str(self.path))
        return json.loads(self.path.read_text(encoding="utf-8"))["entries"]


@pytest.fixture
def hack(qtbot, tmp_path) -> Hack:
    return Hack(qtbot, tmp_path)


def test_break_refresh_fix_refresh_ends_where_it_started(hack, captured_alerts) -> None:
    window = hack.window
    window._load_project(str(hack.path))
    file, cut, palette = hack.entries
    for entry in (cut, palette, file):  # all three with a document, file on screen
        window._activate_entry(entry)
    before = hack.saved()
    colors = list(palette.doc.palette.colors)
    captured_alerts.clear()

    hack.take_away()
    hack.refresh()
    assert window._doc.pixel_config.interpret_preset_id == FALLBACK
    assert window._pixel_preset_id() == FALLBACK
    assert cut.doc.tilemap_config.interpret_preset_id == "preset.tilemap.snes-bg"
    assert not window._project_is_dirty()
    assert [title for title, _ in captured_alerts] == ["celPix - missing formats"]
    assert hack.saved() == before

    captured_alerts.clear()
    hack.put_back()
    hack.refresh()
    assert window._doc is file.doc
    assert window._doc.pixel_config.interpret_preset_id == PIXEL
    assert window._pixel_preset_id() == PIXEL
    assert (window._offset, window._nudge) == (1500, 3)
    assert window._palette_row.value() == 20
    assert len(cut.doc.cells) == 64
    assert palette.doc.palette.colors == colors
    assert not window._project_is_dirty()
    assert captured_alerts == []
    assert "3 missing formats restored" in window.statusBar().currentMessage()
    assert hack.saved() == before


def test_opened_without_the_plugin_then_installed(hack, captured_alerts) -> None:
    window = hack.window
    before = json.loads(hack.path.read_text(encoding="utf-8"))["entries"]
    hack.take_away()
    window._load_project(str(hack.path))
    file, cut, _palette = hack.entries
    window._activate_entry(cut)
    window._activate_entry(file)
    # The stand-in's tiles are four times the size, so it cannot show tile 1500.
    assert window._offset < 512
    saved = hack.saved()
    assert saved[0]["session"] == before[0]["session"]
    assert saved[0]["view"] == before[0]["view"]
    assert saved[1]["tilemap_preset_id"] == TILEMAP
    assert saved[1]["inputs"] == before[1]["inputs"]
    assert len(captured_alerts) == 1

    hack.put_back()
    hack.refresh()
    assert window._doc.pixel_config.interpret_preset_id == PIXEL
    assert (window._offset, window._nudge) == (1500, 3)
    assert cut.tilemap_preset_id == TILEMAP
    assert not window._project_is_dirty()


def test_undo_steps_name_the_format_the_entry_wanted(hack) -> None:
    """Both ways across the plugin's return: a step taken on the stand-in lands on
    the format it stood for, and one reaching back to a format that has gone
    lands on its stand-in, still wanting it."""
    window = hack.window
    window._load_project(str(hack.path))
    file, cut, _palette = hack.entries
    window._pick_pixel_preset("preset.pixel.gb-2bpp")
    hack.take_away()
    hack.refresh()

    window._undo_stack.undo()
    assert window._doc.pixel_config.interpret_preset_id == FALLBACK
    assert hack.saved()[0]["session"]["pixel_preset_id"] == PIXEL
    window._undo_stack.redo()
    assert hack.saved()[0]["session"]["pixel_preset_id"] == "preset.pixel.gb-2bpp"
    window._undo_stack.undo()
    window._pick_pixel_preset("preset.pixel.gb-2bpp")
    window._pick_palette_view_format("preset.palette.rgb888")
    window._activate_entry(cut)
    combo = window._tilemap_preset
    combo.setCurrentIndex(combo.findData("preset.tilemap.gbc-bg"))
    window._on_tilemap_preset_change(combo.currentIndex())
    assert cut.tilemap_preset_id == "preset.tilemap.gbc-bg"

    hack.put_back()
    hack.refresh()
    assert cut.tilemap_preset_id == "preset.tilemap.gbc-bg"  # the user's choice
    window._undo_stack.undo()
    assert cut.tilemap_preset_id == TILEMAP
    window._undo_stack.undo()
    assert file.session.palette_view_preset_id == PALETTE
    window._undo_stack.undo()
    assert window._doc.pixel_config.interpret_preset_id == PIXEL
    assert file.session.stand_ins == {}


def test_unsaved_pixels_cross_both_refreshes(hack) -> None:
    window = hack.window
    window._load_project(str(hack.path))
    file, cut, _palette = hack.entries
    edited = b"\xff" * 8 + file.doc.pixel_data[8:]
    file.doc.pixel_data = edited
    file.pixel_revision += 1
    window._activate_entry(cut)  # off screen, where the re-read is the new route

    for change in (hack.take_away, hack.put_back):
        change()
        hack.refresh()
        assert file.doc.pixel_data == edited
        assert file.pixel_dirty
    assert file.doc.pixel_config.interpret_preset_id == PIXEL


def test_unsaved_colors_cross_in_the_bytes_or_are_said_to_be_dropped(
    hack, captured_alerts
) -> None:
    """A palette file's edit is in its bytes and survives both refreshes. An
    Offset palette's is a splice in the format that went, with nothing left to
    encode it: the refresh says so rather than draw or write it wrongly."""
    red = 0xFFFF0000
    window = hack.window
    window._load_project(str(hack.path))
    file, _cut, palette = hack.entries
    assert window._load_palette_at_offset(0)
    assert window._doc.palette_config.interpret_preset_id == PALETTE
    window._write_colors_at(1, [red], 1, "paste")
    window._activate_entry(palette)
    window._write_colors_at(1, [red], 1, "paste")
    captured_alerts.clear()

    hack.take_away()
    hack.refresh()
    assert len(captured_alerts) == 1
    assert file.doc.palette_edits == set() and not file.palette_dirty
    hack.put_back()
    hack.refresh()
    assert palette.doc.palette.colors[1] == red and palette.pixel_dirty
    assert len(captured_alerts) == 1

    window._undo_stack.undo()
    window._undo_stack.undo()
    window._undo_stack.redo()
    assert file.doc.palette.colors[1] == red and file.palette_dirty


def test_a_palette_step_lands_in_the_format_it_wanted(hack) -> None:
    window = hack.window
    window._load_project(str(hack.path))
    file, _cut, palette = hack.entries
    window._use_palette_entry(palette)
    whole = list(window._doc.palette.colors)
    hack.take_away()
    hack.refresh()
    assert window._doc.palette.colors != whole

    window._palette_preset.setCurrentIndex(
        window._palette_preset.findData("preset.palette.rgb565")
    )
    assert palette.palette_preset_id == "preset.palette.rgb565"
    hack.put_back()
    hack.refresh()
    window._undo_stack.undo()
    assert palette.palette_preset_id == PALETTE
    assert window._doc.palette.colors == whole
    assert hack.saved()[0]["session"]["palette_preset_id"] == PALETTE


def test_a_slice_cut_on_a_stand_in_wants_its_parents_format(hack) -> None:
    window = hack.window
    hack.take_away()
    window._load_project(str(hack.path))
    window._add_slice(slice_of(window._workspace.current, "tiles", 0, 64))
    tiles = window._workspace.current
    assert tiles.name == "tiles"
    assert tiles.session.pixel_preset_id == FALLBACK

    hack.put_back()
    hack.refresh()
    assert tiles.session.pixel_preset_id == PIXEL
    assert window._doc.pixel_config.interpret_preset_id == PIXEL


def test_the_stage_pickers_keep_a_plugin_that_is_not_installed(qtbot) -> None:
    """Accepting a dialog opened for another change must not replace it."""
    held = FileStages("container.gone", "reshape.gone", "compression.gone")
    rows = FileStageRows(
        default_registry(), writable_only=False, on_change=lambda *_: None
    )
    for combo in rows.pickers:
        qtbot.addWidget(combo)
    rows.fill(ContentKind.PIXELS, held)
    assert rows.stages() == held
