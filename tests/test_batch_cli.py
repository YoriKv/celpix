"""``celpix --export`` and ``--import``: a project's graphics out and back in
with no window, and what each refuses."""

from __future__ import annotations

import hashlib
import json

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from celpix import app
from celpix.core.capabilities import ContentKind
from celpix.plugins.builtins.lz_command import compress
from celpix.project.workspace import (
    CompositePiece,
    EntryKind,
    TileMode,
    TileSource,
    exportable_entries,
    new_composite,
)
from celpix.ui.main_window import MainWindow
from celpix.ui.settings import clear_recent_projects, load_recent_projects

TILE = 32  # one 4bpp tile


def _windows() -> int:
    return sum(isinstance(w, MainWindow) for w in QApplication.topLevelWidgets())


@pytest.fixture
def celpix(tmp_path, monkeypatch, capsys):
    """Run the command line in this process; ``(status, stdout, stderr)``."""
    monkeypatch.setattr(app, "_app_data_dir", lambda: tmp_path / "appdata")
    qapp = QApplication.instance()
    before = (qapp.applicationName(), qapp.applicationVersion())

    def run(*argv):
        windows = _windows()
        status = app.main(["celpix", *map(str, argv)])
        assert _windows() == windows
        return status, *capsys.readouterr()

    yield run
    qapp.setApplicationName(before[0])
    qapp.setApplicationVersion(before[1])
    assert load_recent_projects() == []
    assert not (tmp_path / "appdata").exists()


class Project:
    """A saved project: a ROM with raw, overlapping and packed slices, a palette
    whose first row repeats a color, and a tilemap bound to one of the slices."""

    def __init__(self, qtbot, tmp_path) -> None:
        self.stream = compress(
            bytes((i // 32) & 0xFF for i in range(TILE * 8)), big_endian_offsets=True
        )
        image = bytearray((i * 13 + 1) & 0xFF for i in range(0x800))
        image[0x400 : 0x400 + len(self.stream)] = self.stream
        self.rom = tmp_path / "game.4bpp.sfc"
        self.rom.write_bytes(image)
        colors = [0x0400 * (n % 5) + n * 3 for n in range(32)]
        colors[9] = colors[3]
        pal = tmp_path / "colors.pal"
        pal.write_bytes(b"".join(c.to_bytes(2, "little") for c in colors))
        cells = tmp_path / "map.bin"
        cells.write_bytes(bytes(range(4)) * 32)
        self.path = tmp_path / "game.celpix"
        self.window = MainWindow()
        qtbot.addWidget(self.window)
        self.window._load_pixel(str(self.rom))
        ws = self.window._workspace
        file = ws.current
        self.tiles = ws.add_slice(file.path, "tiles", 0, TILE * 16)
        ws.add_slice(file.path, "tail", TILE * 8, TILE * 8)
        self.packed = ws.add_slice(
            file.path,
            "packed",
            0x400,
            len(self.stream),
            compression_id="compression.lz2",
        )
        self.window._add_palette_file(str(pal), preset_id="preset.palette.bgr555")
        palette = next(e for e in ws.entries if e.kind is EntryKind.PALETTE)
        self.window._activate_entry(self.tiles)
        self.window._use_palette_entry(palette)
        self.window._load_pixel(str(cells), content_kind=ContentKind.TILEMAP)
        ws.current.tile_source = TileSource(mode=TileMode.ENTRY, entry=self.tiles)
        self.window._reload_tilemap(ws.current)
        self.window._save_project_to(str(self.path))
        clear_recent_projects()

    def state(self):
        return [
            (p.name, p.stat().st_mtime_ns, hashlib.sha1(p.read_bytes()).digest())
            for p in sorted(self.path.parent.iterdir())
            if p.is_file()
        ]


@pytest.fixture
def project(qtbot, tmp_path):
    return Project(qtbot, tmp_path)


def _edit(path, x: int, y: int) -> int:
    """Move one pixel of the indexed PNG at ``path`` to another index."""
    image = QImage(str(path))
    assert image.format() == QImage.Format.Format_Indexed8
    index = 1 + image.pixelIndex(x, y) % 8
    image.setPixel(x, y, index)
    assert image.save(str(path))
    return index


def test_refusals_come_before_any_window(project, tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    for argv in (
        ["--export", folder],  # no project
        ["--export", folder, project.rom],  # not a project
        ["--import", folder, project.rom],
        ["--import", tmp_path / "gone", project.path],
        ["--export", project.rom, project.path],  # a file where a folder goes
        ["--export", folder, "--import", folder, project.path],
        ["--export", folder, "--type", "pixels", project.path],
        ["--trust-plugins", project.path],
        ["--exp", folder, project.path],  # not shortened: Qt would have a window
    ):
        with pytest.raises(SystemExit) as caught:
            app._parse_args(app._build_parser(), [str(arg) for arg in argv])
        assert caught.value.code == 2


def test_only_the_full_option_names_ask_for_a_batch():
    assert app._is_batch(["--export", "x", "p.celpix"])
    assert app._is_batch(["--import=x", "p.celpix"])
    assert not app._is_batch(["p.celpix", "--", "--export"])


def test_export_writes_what_the_menu_writes(project, celpix, tmp_path):
    menu = tmp_path / "menu"
    menu.mkdir()
    project.window._bulk_export(
        exportable_entries(project.window._workspace), str(menu)
    )
    before = project.state()
    out = tmp_path / "made" / "out"
    status, said, errors = celpix("--export", out, project.path)
    assert (status, errors) == (0, "")
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {
        p.name: p.read_bytes() for p in menu.iterdir()
    }
    assert len(list(out.iterdir())) == 4
    assert said.count("wrote ") == 4
    assert project.state() == before


def test_an_unedited_export_imports_as_nothing(project, celpix, tmp_path):
    out = tmp_path / "out"
    celpix("--export", out, project.path)
    (out / "notes.png").write_bytes(b"not one of ours")
    before = project.state()
    status, said, errors = celpix("--import", out, project.path)
    assert (status, errors) == (0, "")
    assert "0 imported, 3 unchanged, 1 skipped, 1 ignored, 0 failed" in said
    assert "skipped map.bin (map.png)" in said
    assert "ignored notes.png" in said
    assert project.state() == before


def test_one_edited_image_changes_only_its_own_pixel(project, celpix, tmp_path):
    """The unedited images over the same bytes - ``tail`` shows the second half
    of ``tiles`` - must not put the old pixels back, and the palette's repeated
    color must not move a pixel off its slot."""
    out = tmp_path / "out"
    celpix("--export", out, project.path)
    # Tile 8 of ``tiles``, which is the first of ``tail``.
    index = _edit(out / "game.4bpp_tiles.png", 8 * 8 + 5, 2)
    rom, saved = project.rom.read_bytes(), project.path.read_bytes()
    status, said, errors = celpix("--import", out, project.path)
    assert (status, errors) == (0, "")
    assert "1 imported, 2 unchanged" in said
    assert "colors matched exactly" in said

    # Row 2 of an SNES 4bpp tile: planes 0-1 at 4-5, planes 2-3 at 20-21.
    expected = bytearray(rom)
    bit = 1 << (7 - 5)
    for plane, at in enumerate((4, 5, 20, 21)):
        at += TILE * 8
        expected[at] = expected[at] & ~bit | (bit if index >> plane & 1 else 0)
    assert project.rom.read_bytes() == expected
    assert expected != rom
    assert project.path.read_bytes() == saved


def test_two_images_of_the_same_bytes_both_land_or_say_so(project, celpix, tmp_path):
    """Two slices keep both edits, since each writes only what it changed. A
    composite is assembled out of its piece as edited, so its older image takes
    the piece's edit back - which must not pass for a success."""
    out = tmp_path / "out"
    celpix("--export", out, project.path)
    pristine = (out / "game.4bpp_tiles.png").read_bytes()
    _edit(out / "game.4bpp_tiles.png", 8 * 8, 0)
    _edit(out / "game.4bpp_tail.png", 5, 5)
    status, said, _errors = celpix("--import", out, project.path)
    assert status == 0 and "2 imported" in said
    celpix("--export", tmp_path / "again", project.path)
    after = QImage(str(tmp_path / "again" / "game.4bpp_tiles.png"))
    before = QImage.fromData(pristine)
    moved = [
        (x, y)
        for y in range(after.height())
        for x in range(after.width())
        if after.pixelIndex(x, y) != before.pixelIndex(x, y)
    ]
    assert moved == [(8 * 8, 0), (8 * 8 + 5, 5)]

    window = project.window
    window._workspace.entries.append(
        new_composite("both", [CompositePiece(project.packed)])
    )
    window._save_project_to(str(project.path))
    clear_recent_projects()
    celpix("--export", out, project.path)
    _edit(out / "game.4bpp_packed.png", 0, 0)
    _edit(out / "both.png", 9, 0)
    status, said, errors = celpix("--import", out, project.path)
    assert status == 1
    assert "failed: packed" in errors and "replaced it" in errors


def test_what_cannot_be_saved_fails_and_the_rest_is_saved(project, celpix, tmp_path):
    """A packed slice that outgrew its slot stays out of the file; an edit to
    another slice of that file is written all the same."""
    out = tmp_path / "out"
    celpix("--export", out, project.path)
    _edit(out / "game.4bpp_tiles.png", 0, 0)
    noisy = out / "game.4bpp_packed.png"
    image = QImage(str(noisy))
    for y in range(8):
        for x in range(64):
            image.setPixel(x, y, (x * x * 7 + y * 31 + x * y) % 16)
    assert image.save(str(noisy))
    rom = project.rom.read_bytes()
    status, said, errors = celpix("--import", out, project.path)
    assert status == 1
    assert "failed: packed" in errors and "not saved" in errors
    assert "1 imported, 1 unchanged, 1 skipped, 0 ignored, 1 failed" in said
    after = project.rom.read_bytes()
    assert after[: TILE * 16] != rom[: TILE * 16]
    assert after[TILE * 16 :] == rom[TILE * 16 :]


def test_an_entry_drawn_through_a_stand_in_is_never_written(project, celpix, tmp_path):
    """With its palette file gone a graphic opens on the default colors, and an
    image fitted to those would land on the wrong slots."""
    out = tmp_path / "out"
    celpix("--export", out, project.path)
    (tmp_path / "colors.pal").unlink()
    before = project.state()
    status, _said, errors = celpix("--import", out, project.path)
    assert status == 1
    assert "file not found" in errors
    assert "failed: tiles" in errors and "palette could not be read" in errors
    assert project.state() == before
    # The export of it is written, and does not pass for the real one.
    status, _said, errors = celpix("--export", tmp_path / "again", project.path)
    assert status == 1 and "not the real picture" in errors


def test_a_missing_format_is_named_and_the_project_keeps_it(project, celpix, tmp_path):
    """The entry it draws is refused; one that names it only for the toolbar's
    compression preview draws the same without it, and is not."""
    out = tmp_path / "out"
    celpix("--export", out, project.path)
    _edit(out / "game.4bpp_tiles.png", 0, 0)
    raw = json.loads(project.path.read_text(encoding="utf-8"))
    rows = {row["name"]: row for row in raw["entries"]}
    rows["tiles"]["session"]["pixel_preset_id"] = "preset.pixel.gone"
    rows["tail"]["session"] = {"compression_id": "compression.gone"}
    project.path.write_text(json.dumps(raw), encoding="utf-8")
    before = project.state()
    status, _said, errors = celpix("--import", out, project.path)
    assert status == 1
    assert "the format preset.pixel.gone is not installed" in errors
    assert "failed: tiles" in errors and "failed: tail" not in errors
    assert project.state() == before


def test_an_untrusted_plugin_is_declined_and_named(project, celpix, tmp_path):
    folder = tmp_path / "plugins" / "pixel"
    folder.mkdir(parents=True)
    ran = tmp_path / "ran"
    (folder / "mine.py").write_text(f"open({str(ran)!r}, 'w').close()\n")
    _status, _said, errors = celpix("--export", tmp_path / "out", project.path)
    assert errors.count("declined an untrusted code plugin") == 1
    assert "mine.py" in errors
    assert not ran.exists()


def test_a_view_the_export_does_not_follow_is_refused(project, celpix, tmp_path):
    """Pinned palette rows are folded into the exported indices, and an import
    has one row to fit to: every pinned tile would be rewritten."""
    window = project.window
    window._activate_entry(project.tiles)
    regions = project.tiles.doc.view.palette_regions
    project.tiles.doc.view.palette_regions = regions.assigned([(0, 4 * 64)], 1)
    window._save_project_to(str(project.path))
    clear_recent_projects()
    out = tmp_path / "out"
    celpix("--export", out, project.path)
    _edit(out / "game.4bpp_tiles.png", 8 * 8, 0)
    before = project.state()
    status, _said, errors = celpix("--import", out, project.path)
    assert status == 1 and "pinned palette rows" in errors
    assert project.state() == before
