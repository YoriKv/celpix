"""With a block pattern on, every tile of a file is drawn somewhere.

In View > Entire File that means in the one picture; paged, at some position the
row and page steps land on. Both turn on how many tile rows a run of tiles needs
once its last block row is incomplete or a column is left over beside the
blocks, which a division by the column count gets wrong.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt

from celpix.core.arrangement import BLOCK_ORDERS, BlockLayout, WindowShape
from celpix.core.document import Document
from celpix.core.index_grid import IndexGrid
from celpix.core.palette import Palette
from celpix.pipeline.pathway import PathwayConfig
from celpix.pipeline.render import compose_tiles
from celpix.plugins.base import FileRef
from uihelpers import _open_big

_PAGE_DOWN = (Qt.Key.Key_PageDown, False, False)


def _numbered(count: int) -> Document:
    """A document of 2x1-pixel tiles, each holding its own number from 1 up."""
    return Document(
        pixel_data=b"".join((i + 1).to_bytes(2, "big") for i in range(count)),
        bytes_per_tile=2,
        tile_width=2,
        tile_height=1,
        palette=Palette.default(4),
        pixel_config=PathwayConfig(source=FileRef("x"), interpret_preset_id="p"),
        palette_config=PathwayConfig(source=FileRef(""), interpret_preset_id="q"),
    )


def _drawn(doc: Document, window: WindowShape, origin: int) -> set[int]:
    """The tiles the view's own compose draws with its window at ``origin``."""
    data = doc.window_bytes(origin, window.layout.columns * window.rows)
    tiles = [IndexGrid(2, 1, data[i : i + 2]) for i in range(0, len(data), 2)]
    image = compose_tiles(tiles, window.layout, window.rows)
    pixels = bytes(image.data)
    return {
        int.from_bytes(pixels[i : i + 2], "big") - 1 for i in range(0, len(pixels), 2)
    } - {-1}


@pytest.mark.parametrize("order", BLOCK_ORDERS)
@pytest.mark.parametrize(
    ("columns", "block", "rows", "count"),
    [
        (16, (2, 2), 16, 272),
        (16, (2, 2), 4, 272),
        (16, (2, 2), 4, 256),
        (16, (2, 2), 4, 261),
        (16, (4, 4), 4, 288),
        (16, (1, 1), 4, 277),
        (15, (2, 2), 4, 180),
        (15, (2, 2), 2, 180),  # one block row on screen, and a column left over
        (16, (2, 2), 3, 128),
        (16, (4, 4), 6, 300),
    ],
)
def test_every_tile_is_drawn(columns, block, rows, count, order) -> None:
    doc = _numbered(count)
    layout = BlockLayout(columns, *block, order)
    every = set(range(count))
    assert _drawn(doc, WindowShape(layout, layout.rows_for(count)), 0) == every

    window = WindowShape(layout, rows)
    last = doc.last_page_tile_offset(window)
    for step in (window.row_step, window.page_step):
        assert last % window.row_step == 0
        seen = set()
        for origin in (*range(0, last, step), last):
            seen |= _drawn(doc, window, origin)
        assert seen == every


def test_the_last_page_never_starts_past_the_last_tile() -> None:
    # One row of a 2x2 pattern can never show a block whole.
    window = WindowShape(BlockLayout(16, 2, 2), 1)
    assert _numbered(64).last_page_tile_offset(window) == 32


def test_the_2d_walk_keeps_its_origin_on_a_tile_row() -> None:
    # A column is left over, so a block row (28 tiles) is not a whole number of
    # the 15-tile rows the walk interleaves.
    window = WindowShape(BlockLayout(15, 2, 2), 4, two_dimensional=True)
    assert window.row_step == 30
    assert _numbered(180).last_page_tile_offset(window) % 15 == 0


def _marked_snes_tile(index: int) -> bytes:
    """An SNES 4bpp tile whose first pixel row spells ``index`` in hex digits,
    after a 1 that tells it from a blank."""
    planes = [0, 0, 0, 0]
    for x, digit in enumerate((1, index >> 8 & 15, index >> 4 & 15, index & 15)):
        for bit in range(4):
            planes[bit] |= (digit >> bit & 1) << (7 - x)
    tile = bytearray(32)
    tile[0], tile[1], tile[16], tile[17] = planes
    return bytes(tile)


def _tiles_on_screen(window) -> set[int]:
    grid = window._window_grid()
    found = set()
    for y in range(0, grid.height, 8):
        for x in range(0, grid.width, 8):
            mark, a, b, c = (grid.get(x + i, y) for i in range(4))
            if mark:
                found.add(a << 8 | b << 4 | c)
    return found


def test_a_window_with_blocks_reaches_every_tile(qtbot, tmp_path, monkeypatch) -> None:
    # 15 columns of 2x2 blocks: a column is left over, and the last of the
    # block rows is incomplete.
    window = _open_big(qtbot, tmp_path, monkeypatch, tiles=180)
    window._doc.pixel_data = b"".join(_marked_snes_tile(i) for i in range(180))
    window._columns.setValue(15)
    window._block_cols.setValue(2)
    window._block_rows.setValue(2)
    window._rows.setValue(4)

    window._entire_file.setChecked(True)
    assert set(range(180)) - _tiles_on_screen(window) == set()
    window._entire_file.setChecked(False)

    seen = _tiles_on_screen(window)
    while True:
        before = window._offset
        window._nav_keys[_PAGE_DOWN]()
        if window._offset == before:
            break
        seen |= _tiles_on_screen(window)
    assert set(range(180)) - seen == set()
