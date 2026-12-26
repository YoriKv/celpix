"""An indexed image keeps its own indices where the palette row agrees."""

from __future__ import annotations

from celpix.core.index_grid import IndexGrid
from celpix.pipeline import importer
from celpix.ui import export, render_bridge
from celpix.ui.main_window import MainWindow

BLACK = 0xFF000000
WHITE = 0xFFFFFFFF
RED = 0xFFFF0000
CLEAR_BLACK = 0x00000000


def _fit(indices: list[int], table: list[int], colors: list[int]):
    """One row of pixels fitted as one tile: its indices, and the report."""
    width = len(indices)
    result = importer.import_indexed_image(
        IndexGrid(width, 1, bytes(indices)),
        table,
        importer.ImportTarget(width, 1, tuple(colors)),
    )
    return list(result.tiles[0].data), result.report


def test_a_repeated_color_stays_on_its_own_slot() -> None:
    row = [BLACK, RED, WHITE, RED]
    indices, report = _fit([3, 1, 3, 0], row, row)
    assert indices == [3, 1, 3, 0]
    assert (report.pixels, report.exact_pixels) == (4, 4)
    assert (report.source_colors, report.exact_colors) == (2, 2)


def test_an_index_the_row_disagrees_with_is_matched_by_color() -> None:
    # Index 1 is white here and red in the row; index 5 is past the row's end;
    # index 2 agrees; index 4 is a color the row does not hold at all.
    table = [BLACK, WHITE, WHITE, RED, 0xFFFE0000, RED]
    indices, report = _fit([1, 5, 2, 4], table, [BLACK, RED, WHITE])
    assert indices == [2, 1, 2, 1]
    assert (report.pixels, report.exact_pixels) == (4, 3)
    assert (report.source_colors, report.exact_colors) == (3, 2)


def test_a_clear_entry_zero_takes_only_a_clear_index_zero() -> None:
    row = [CLEAR_BLACK, RED, BLACK]
    assert _fit([0, 1], [BLACK, RED], row)[0] == [2, 1]
    assert _fit([0, 1], [CLEAR_BLACK, RED], row)[0] == [0, 1]
    # A blank sheet uses no drawn color at all, and is still blank.
    assert _fit([0, 0], [CLEAR_BLACK, RED], row)[0] == [0, 0]


def test_all_clear_pixels_are_opaque_whatever_an_unused_entry_says() -> None:
    # The pixels that exist carry no alpha, so theirs is read as unwritten; the
    # opaque entry nothing uses must not change that.
    assert _fit([0, 0], [0x00FF0000, WHITE], [BLACK, WHITE, RED])[0] == [2, 2]


def test_the_image_side_drops_scanline_padding_and_widens_two_color_images() -> None:
    from PySide6.QtGui import QImage

    grid = IndexGrid(5, 2, bytes([0, 1, 1, 0, 1, 1, 0, 0, 1, 1]))
    image = render_bridge.indexed_image(grid, [WHITE, WHITE])
    assert render_bridge.indexed_grid_from_image(image) == (grid, [WHITE, WHITE])
    mono = image.convertToFormat(QImage.Format.Format_Mono)
    mono.setColorTable([RED, WHITE])
    expected = [mono.pixelIndex(x, y) for y in range(2) for x in range(5)]
    widened, table = render_bridge.indexed_grid_from_image(mono)
    assert (list(widened.data), table) == (expected, [RED, WHITE])
    argb = image.convertToFormat(QImage.Format.Format_ARGB32)
    assert render_bridge.indexed_grid_from_image(argb) is None


def test_an_exported_sheet_imports_back_byte_for_byte(qtbot, tmp_path) -> None:
    source = tmp_path / "sheet.4bpp.sfc"
    source.write_bytes(bytes((i * 13 + 1) & 0xFF for i in range(32 * 8)))
    window = MainWindow()
    qtbot.addWidget(window)
    window._load_pixel(str(source))
    colors = window._doc.palette.colors
    colors[9] = colors[3]
    original = window._doc.pixel_data
    png = str(tmp_path / "sheet.png")
    export.save_png(export.document_image(window._doc, window._registry), png)

    # Blanked first, so the bytes can only have come back out of the image.
    window._doc.pixel_data = bytes(len(original))
    window._import_png_at(0, png)
    assert window._doc.pixel_data == original
